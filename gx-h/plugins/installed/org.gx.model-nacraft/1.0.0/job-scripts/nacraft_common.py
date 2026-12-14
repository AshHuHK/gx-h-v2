"""Shared thin adapter driving OTeam-AI4S/NACraft inside GX isolated GPU jobs.

Design invariants:
1. Single Boltz-1 0.4.1 checkpoint load per Job; strict SHA-256 verification of boltz1_conf.ckpt & ccd.pkl.
2. Explicit positive seeding across Python/NumPy/PyTorch and any tied NA-MPNN/LigandMPNN redesign subprocess
   (avoiding seed=0 which causes NA-MPNN to draw a random seed).
3. Bound-entity-first handoff manifests via shared `gx_struct_math.handoff_prep` (preserving non-polymer
   CCD/SMILES ligands and multi-state `(candidate_id, state_idx)` entity identity without ever silently
   dropping a required target).
4. Explicit `model_identity` (`architecture_family="boltz1"`, `stage_role="generation"`) + append-only
   `lineage_chain` so Boltz-1 self-refold metrics are separated from cross-architecture orthogonal evidence.
5. Optional MSA bridging from `af3-msa-template-search@3` `data.json` into both NACraft's Boltz-1 post-refold
   presearch cache and downstream `af3-request.json`, with honest per-stage MSA accounting.
6. Incremental atomic progress saves after each completed design (no second soft-stop scheduler; GX runner
   owns wall_seconds).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

COHORT_SCHEMA = "gx.candidate_cohort/4"

BOLTZ1_CKPT = {
    "filename": "boltz1_conf.ckpt",
    "sha256": "fea245d912c570ec117b2277c2719f312a6fc109c07b6f6ef741690ee775c2f5",
    "bytes": 3595352714,
}
BOLTZ1_CCD = {
    "filename": "ccd.pkl",
    "sha256": "2d3b2f03a3c5665944adba51e33263511e51b21c9cd05d902f9c4b7c1e58d2f4",
    "bytes": 345859128,
}
NAMPNN_CKPT_SHA256 = "5fb12951a0ad3ee44b91f33b7dd19114e755b49eb577d9eb1be71b24b7e49e4c"

_CHAIN_ALPHABET = "BCDEFGHIJKLMNOPQRSTUVWXYZ"
_UINT32_MAX = (1 << 32) - 1


def effective_uint32_seed(value: int, *, salt: str = "") -> int:
    """Preserve positive uint32 seeds verbatim; deterministically fold out-of-range seeds into [1, 2**32 - 1]."""
    v = int(value)
    if 1 <= v <= _UINT32_MAX:
        return v
    digest = hashlib.sha256(f"gx-nacraft-seed:{v}:{salt}".encode("utf-8")).digest()
    return 1 + (int.from_bytes(digest[:4], "big") % _UINT32_MAX)


def build_motif_loss_cfg(motif_index: int = 0, *, state: int = 0) -> dict[str, Any]:
    """Build upstream-compatible MotifLoss config using integer index into `motif_templates` (NACraft/main.py:100)."""
    return {"type": "MotifLoss", "state": int(state), "motif": int(motif_index)}


def load_gx_struct_math(structure_lib: Path | None = None):
    """Return the PEP 660 installed `gx_bio_entity` library (no legacy `gx_struct_math` import)."""
    import gx_bio_entity as gbe  # type: ignore[import-not-found]
    return gbe


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_bool(val: str) -> bool:
    low = str(val).strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise ValueError(f"Expected boolean string 'true' or 'false', got {val!r}")


def write_json_atomic(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def revcomp_dna(seq: str) -> str:
    return seq.upper().translate(str.maketrans("ACGT", "TGCA"))[::-1]


def verify_boltz1_assets(weights_dir: Path) -> dict[str, dict[str, Any]]:
    verified: dict[str, dict[str, Any]] = {}
    for key, spec in (("checkpoint", BOLTZ1_CKPT), ("ccd", BOLTZ1_CCD)):
        p = weights_dir / spec["filename"]
        if not p.is_file():
            raise FileNotFoundError(f"Boltz-1 asset absent: {p}")
        nbytes = p.stat().st_size
        if nbytes != spec["bytes"]:
            raise ValueError(f"{spec['filename']} size mismatch: {nbytes} != {spec['bytes']}")
        got = sha256_file(p)
        if got != spec["sha256"]:
            raise ValueError(f"{spec['filename']} SHA-256 mismatch: {got} != {spec['sha256']}")
        verified[key] = {"filename": spec["filename"], "sha256": got, "bytes": nbytes, "path": str(p)}
    return verified


def parse_entity_spec_list(raw: str) -> list[tuple[str, str]]:
    """Parse target entity list from JSON array or semicolon-delimited `'type:value'` strings.

    Supported mol_types (matching upstream NACraft/designer.py):
      protein, rna, dna, ccd, ligand (SMILES).
    """
    text = str(raw or "").strip()
    if not text:
        return []
    items: list[Any]
    if text.startswith("["):
        loaded = json.loads(text)
        if not isinstance(loaded, list):
            raise ValueError("JSON entity list must be a list")
        items = loaded
    else:
        items = [tok.strip() for tok in text.split(";") if tok.strip()]

    parsed: list[tuple[str, str]] = []
    for item in items:
        if isinstance(item, Mapping):
            mol_type = str(item.get("mol_type") or item.get("type") or item.get("entity_kind") or "").strip().lower()
            has_ccd = bool(str(item.get("ccd") or "").strip())
            has_smiles = bool(str(item.get("smiles") or "").strip())
            if mol_type == "ligand" and has_ccd and not has_smiles:
                mol_type = "ccd"
            val = str(item.get("value") or item.get("sequence") or item.get("ccd") or item.get("smiles") or "").strip()
        else:
            s = str(item).strip()
            if ":" not in s:
                raise ValueError(f"Target entity {s!r} must have '<type>:<value>' syntax (e.g. 'protein:ACDEF' or 'ccd:GOL')")
            mol_type, val = s.split(":", 1)
            mol_type = mol_type.strip().lower()
            val = val.strip()
        if mol_type in ("peptide", "peptide_l"):
            mol_type = "protein"
        elif mol_type == "smiles":
            mol_type = "ligand"
        if mol_type not in ("protein", "rna", "dna", "ccd", "ligand"):
            raise ValueError(f"Unsupported NACraft target entity type: {mol_type!r}")
        if not val:
            raise ValueError(f"Empty value for target entity type {mol_type!r}")
        if mol_type in ("protein", "rna", "dna", "ccd"):
            val = val.upper()
        parsed.append((mol_type, val))
    return parsed


def load_target_spec(sm, path: Path | None) -> tuple[dict[str, Any] | None, list[str], list[Any], str | None]:
    prep = sm.prepare_target_inputs(target_spec_path=path)
    return prep["target_spec"], prep["target_chains"], prep["hotspots"], prep["target_id"]


def extract_target_instances_from_structure(
    sm,
    structure_path: Path,
    *,
    target_chain: str = "",
    target_chains: Sequence[str] = (),
    target_spec: Mapping[str, Any] | None = None,
) -> tuple[list[tuple[str, str]], dict[str, str], list[dict[str, Any]]]:
    """Delegate directly to unified `gx_bio_entity.prepare_target_inputs`."""
    prep = sm.prepare_target_inputs(
        structure_path=structure_path,
        target_chain=target_chain,
        target_chains=target_chains,
        target_spec=target_spec,
    )
    return prep["target_entities"], prep["source_chain_map"], prep["resolved_instances"]


def extract_entities_from_structure(
    sm,
    structure_path: Path,
    *,
    target_chain: str = "",
    target_chains: Sequence[str] = (),
    target_spec: Mapping[str, Any] | None = None,
) -> tuple[list[tuple[str, str]], dict[str, str]]:
    """Extract ordered NACraft `(mol_type, value)` target entities via shared `gx_struct_math`
    TargetSpec molecular-instance resolution (honoring `molecule` and optional `label_asym_id`)."""
    entities, source_chain_for_idx, _ = extract_target_instances_from_structure(
        sm,
        structure_path,
        target_chain=target_chain,
        target_chains=target_chains,
        target_spec=target_spec,
    )
    return entities, source_chain_for_idx


def build_state_required_entities(
    *,
    state_index: int,
    binder_polymer_type: str,
    binder_sequence: str,
    state_targets: Sequence[tuple[str, str]],
    source_chain_map: Mapping[str, str] | None = None,
    source_entities: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Build the authoritative required-entity manifest matching NACraft/Boltz-1 chain assignment."""
    manifest: list[dict[str, Any]] = [{
        "chain_id": "A",
        "coord_chain_id": "A",
        "source_chain_id": "A",
        "role": "binder",
        "entity_kind": "polymer",
        "polymer_type": binder_polymer_type,
        "sequence": binder_sequence.upper(),
        "state_index": state_index,
    }]
    receptor_chains: list[str] = []
    alpha_idx = 0
    for e_idx, (mol_type, value) in enumerate(state_targets):
        src_ent = (
            source_entities[e_idx]
            if (source_entities is not None and e_idx < len(source_entities) and isinstance(source_entities[e_idx], Mapping))
            else None
        )
        src_hint = str((src_ent or {}).get("source_chain_id") or (source_chain_map or {}).get(str(e_idx)) or "").strip()
        src_label = str((src_ent or {}).get("label_asym_id") or "").strip()
        if mol_type == "dna":
            if alpha_idx + 1 >= len(_CHAIN_ALPHABET):
                raise ValueError("Exceeded chain ID alphabet for state entities")
            cid_fwd = _CHAIN_ALPHABET[alpha_idx]
            cid_rev = _CHAIN_ALPHABET[alpha_idx + 1]
            alpha_idx += 2
            fwd_ent: dict[str, Any] = {
                "chain_id": cid_fwd,
                "coord_chain_id": cid_fwd,
                "source_chain_id": src_hint or cid_fwd,
                "role": "receptor",
                "entity_kind": "polymer",
                "polymer_type": "dna",
                "sequence": value.upper(),
                "state_index": state_index,
            }
            if src_label:
                fwd_ent["source_label_asym_id"] = src_label
            manifest.append(fwd_ent)
            manifest.append({
                "chain_id": cid_rev,
                "coord_chain_id": cid_rev,
                "source_chain_id": cid_rev,
                "auto_generated_complement": True,
                "role": "receptor",
                "entity_kind": "polymer",
                "polymer_type": "dna",
                "sequence": revcomp_dna(value),
                "state_index": state_index,
            })
            receptor_chains.extend([cid_fwd, cid_rev])
            continue

        if alpha_idx >= len(_CHAIN_ALPHABET):
            raise ValueError("Exceeded chain ID alphabet for state entities")
        cid = _CHAIN_ALPHABET[alpha_idx]
        alpha_idx += 1
        receptor_chains.append(cid)
        if mol_type in ("protein", "rna"):
            rec_ent: dict[str, Any] = {
                "chain_id": cid,
                "coord_chain_id": cid,
                "source_chain_id": src_hint or cid,
                "role": "receptor",
                "entity_kind": "polymer",
                "polymer_type": mol_type,
                "sequence": value.upper(),
                "state_index": state_index,
            }
            if src_label:
                rec_ent["source_label_asym_id"] = src_label
            manifest.append(rec_ent)
        elif mol_type == "ccd":
            rec_ent = {
                "chain_id": cid,
                "coord_chain_id": cid,
                "source_chain_id": src_hint or cid,
                "role": "receptor",
                "entity_kind": "ligand",
                "polymer_type": "ligand",
                "ccd_codes": [value.upper()],
                "smiles": None,
                "state_index": state_index,
            }
            if src_label:
                rec_ent["source_label_asym_id"] = src_label
            manifest.append(rec_ent)
        elif mol_type == "ligand":
            rec_ent = {
                "chain_id": cid,
                "coord_chain_id": cid,
                "source_chain_id": src_hint or cid,
                "role": "receptor",
                "entity_kind": "ligand",
                "polymer_type": "ligand",
                "ccd_codes": [],
                "smiles": value,
                "state_index": state_index,
            }
            if src_label:
                rec_ent["source_label_asym_id"] = src_label
            manifest.append(rec_ent)
        else:
            raise ValueError(f"Unsupported mol_type: {mol_type!r}")
    return manifest, receptor_chains


def stage_msa_presearch(
    sm,
    msa_data_path: Path | None,
    stage_dir: Path,
    *,
    bound_targets: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, Any]]:
    """Index an optional `af3-msa-template-search` `data.json` via shared `gx.af3_search_index/1`.

    Separately accounts for:
      1) supplied entries (including query-mismatch & ambiguous same-sequence diagnostics);
      2) entries validly converted to `.a3m` for upstream sequence-keyed Boltz presearch (never
         staging query-mismatched MSAs or silently mixing conflicting same-sequence MSAs);
      3) full per-chain `af3_search_index` passed to shared `serialize_af3_request()`.
    """
    if msa_data_path is None or not msa_data_path.is_file():
        return {}, {}, {
            "supplied": False,
            "source_path": None,
            "source_sha256": None,
            "supplied_entries": 0,
            "invalid_entries": [],
            "ambiguous_sequences": [],
            "converted_for_boltz_presearch": [],
            "skipped_for_boltz_presearch": [],
        }

    data_doc = json.loads(msa_data_path.read_text(encoding="utf-8"))
    search_index = sm.index_af3_search(data_doc)
    a3m_dir = stage_dir / "presearch_a3m"
    a3m_dir.mkdir(parents=True, exist_ok=True)

    nacraft_lookup: dict[str, dict[str, Any]] = {}
    converted_rows: list[dict[str, Any]] = []
    skipped_rows: list[dict[str, Any]] = []

    all_entries = list((search_index.get("by_chain") or {}).values())
    invalid_entries = [e for e in all_entries if not e.get("query_matches_sequence", True)]
    ambiguous_seqs: list[str] = []
    for seq_k, cands in (search_index.get("by_sequence") or {}).items():
        valid_c = [c for c in cands if c.get("query_matches_sequence", True)]
        fps = {(c.get("unpaired_sha256"), c.get("paired_sha256"), c.get("templates_content_sha256")) for c in valid_c}
        if len(fps) > 1:
            ambiguous_seqs.append(seq_k)

    if bound_targets is not None:
        by_seq_resolved: dict[str, list[tuple[Mapping[str, Any], Mapping[str, Any]]]] = {}
        for tgt in bound_targets:
            if str(tgt.get("polymer_type") or "").lower() not in ("protein", "peptide", "peptide_l"):
                continue
            seq = str(tgt.get("sequence") or "").strip().upper()
            cid = str(tgt.get("chain_id") or "").strip()
            src_cid = str(tgt.get("source_chain_id") or "").strip() or None
            if not seq:
                continue
            rec, acc = sm.lookup_msa_template(search_index, chain_id=cid, source_chain_id=src_cid, sequence=seq)
            if rec is None:
                if acc.get("match_mode") not in ("none", None):
                    skipped_rows.append({
                        "chain_id": cid,
                        "source_chain_id": src_cid,
                        "sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest()[:16],
                        "reason": acc["match_mode"],
                    })
                continue
            if rec.get("polymer_type") != "protein" or not str(rec.get("unpairedMsa") or "").strip():
                continue
            by_seq_resolved.setdefault(seq, []).append((tgt, rec))

        for idx, (seq, pairs) in enumerate(by_seq_resolved.items()):
            unique_unpaired = {str(rec.get("unpairedMsa") or "") for _, rec in pairs}
            if len(unique_unpaired) > 1:
                skipped_rows.append({
                    "chain_ids": [str(t.get("chain_id") or "") for t, _ in pairs],
                    "source_chain_ids": [str(t.get("source_chain_id") or "") for t, _ in pairs],
                    "sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest()[:16],
                    "reason": "ambiguous_same_sequence_msa_for_upstream_sequence_keyed_boltz",
                })
                continue
            rec = pairs[0][1]
            unpaired = str(rec.get("unpairedMsa") or "")
            a3m_file = a3m_dir / f"seq_{idx}.a3m"
            a3m_file.write_text(unpaired, encoding="utf-8")
            nacraft_lookup[seq] = {
                "unpairedMsaPath": str(a3m_file),
                "pairedMsaPath": str(a3m_file),
                "templates": [],
                "unpaired_msa_depth": int(rec["unpaired_depth"]),
            }
            converted_rows.append({
                "chain_ids": [str(t.get("chain_id") or "") for t, _ in pairs],
                "source_chain_ids": [str(t.get("source_chain_id") or "") for t, _ in pairs],
                "sequence_length": len(seq),
                "sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest()[:16],
                "unpaired_msa_depth": int(rec["unpaired_depth"]),
                "a3m_path": str(a3m_file),
            })
    else:
        for idx, (seq, cands) in enumerate((search_index.get("by_sequence") or {}).items()):
            if seq in ambiguous_seqs:
                skipped_rows.append({
                    "sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest()[:16],
                    "reason": "ambiguous_same_sequence_msa_for_upstream_sequence_keyed_boltz",
                })
                continue
            prot_cands = [c for c in cands if c.get("polymer_type") == "protein"]
            if not prot_cands:
                continue
            valid_cands = [c for c in prot_cands if c.get("query_matches_sequence", True)]
            if not valid_cands:
                skipped_rows.append({
                    "source_chain_id": prot_cands[0].get("chain_id"),
                    "sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest()[:16],
                    "reason": "a3m_query_mismatch",
                })
                continue
            rec = valid_cands[0]
            unpaired = str(rec.get("unpairedMsa") or "")
            if not unpaired.strip():
                continue
            a3m_file = a3m_dir / f"seq_{idx}.a3m"
            a3m_file.write_text(unpaired, encoding="utf-8")
            nacraft_lookup[seq] = {
                "unpairedMsaPath": str(a3m_file),
                "pairedMsaPath": str(a3m_file),
                "templates": [],
                "unpaired_msa_depth": int(rec["unpaired_depth"]),
            }
            converted_rows.append({
                "source_chain_id": rec.get("chain_id"),
                "sequence_length": len(seq),
                "sequence_sha256": hashlib.sha256(seq.encode("utf-8")).hexdigest()[:16],
                "unpaired_msa_depth": int(rec["unpaired_depth"]),
                "a3m_path": str(a3m_file),
            })

    meta = {
        "supplied": True,
        "source_path": str(msa_data_path),
        "source_sha256": sha256_file(msa_data_path),
        "supplied_entries": len(all_entries),
        "protein_msa_sequences_converted": len(nacraft_lookup),
        "invalid_entries": [
            {
                "kind": r["polymer_type"],
                "source_chain_id": r.get("chain_id"),
                "sequence_sha256": hashlib.sha256(r["sequence"].encode("utf-8")).hexdigest()[:16],
                "validation_error": "a3m_query_mismatch",
            }
            for r in invalid_entries
        ],
        "ambiguous_sequences": [
            hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]
            for s in ambiguous_seqs
        ],
        "converted_for_boltz_presearch": converted_rows,
        "skipped_for_boltz_presearch": skipped_rows,
        "per_entry_summary": [
            {
                "kind": r["polymer_type"],
                "source_chain_id": r.get("chain_id"),
                "sequence_length": len(r["sequence"]),
                "sequence_sha256": hashlib.sha256(r["sequence"].encode("utf-8")).hexdigest()[:16],
                "unpaired_msa_depth": r["unpaired_depth"],
                "paired_msa_depth": r["paired_depth"],
                "template_count": r["template_count"],
                "query_valid": bool(r.get("query_matches_sequence", True)),
                "validation_error": None if r.get("query_matches_sequence", True) else "a3m_query_mismatch",
            }
            for r in all_entries
        ],
    }
    return search_index, nacraft_lookup, meta


def viennarna_2d_observations(seq: str, polymer_type: str) -> dict[str, Any] | None:
    """Record objective ViennaRNA 2D folding metrics (observations only, never a hard gate)."""
    if polymer_type != "rna" or not seq or not (set(seq) <= {"A", "C", "G", "U"}):
        return None
    import RNA

    fc = RNA.fold_compound(seq)
    mfe_ss, mfe = fc.mfe()
    fc.pf()
    cent_ss, _ = fc.centroid()
    ens_div = fc.mean_bp_distance()

    # Count maximal contiguous stems (>=3 bp) and 5'/3' unpaired tails objectively
    pairs: dict[int, int] = {}
    stack: list[int] = []
    for idx, ch in enumerate(mfe_ss):
        if ch == "(":
            stack.append(idx)
        elif ch == ")" and stack:
            i = stack.pop()
            pairs[i] = idx
            pairs[idx] = i
    sorted_open = sorted((i, j) for i, j in pairs.items() if i < j)
    helices_ge3 = 0
    if sorted_open:
        run_len = 1
        for k in range(1, len(sorted_open)):
            pi, pj = sorted_open[k - 1]
            ci, cj = sorted_open[k]
            if ci == pi + 1 and cj == pj - 1:
                run_len += 1
            else:
                if run_len >= 3:
                    helices_ge3 += 1
                run_len = 1
        if run_len >= 3:
            helices_ge3 += 1

    tail_5 = 0
    for ch in mfe_ss:
        if ch == ".":
            tail_5 += 1
        else:
            break
    tail_3 = 0
    for ch in reversed(mfe_ss):
        if ch == ".":
            tail_3 += 1
        else:
            break

    return {
        "sequence": seq,
        "length": len(seq),
        "gc_fraction": round(sum(c in "GC" for c in seq) / len(seq), 4),
        "mfe_kcal_mol": round(float(mfe), 3),
        "mfe_structure": mfe_ss,
        "centroid_structure": cent_ss,
        "mean_bp_distance_ensemble_diversity": round(float(ens_div), 3),
        "rnafold_helices_ge3bp": helices_ge3,
        "rnafold_tail_5_nt": tail_5,
        "rnafold_tail_3_nt": tail_3,
    }


def compute_interface_observations(
    sm,
    selection,
    *,
    clash_cutoff: float = 2.0,
) -> dict[str, Any] | None:
    """Measure water-clean heavy-atom contacts, severe clashes, and min distance on BoundSelection."""
    measured = sm.compute_interface_metrics(
        selection,
        clash_cutoff_angstrom=clash_cutoff,
        contact_cutoff_angstrom=5.0,
    )
    if measured is None or (measured.get("binder_heavy_atoms", 0) == 0 and measured.get("receptor_heavy_atoms", 0) == 0):
        return None
    poly_receptors = [
        e.output_chain_id for e in selection.receptors()
        if e.entity_kind == "polymer" and e.instance is not None
    ]
    non_poly_receptors = [
        e.output_chain_id for e in selection.receptors()
        if e.entity_kind != "polymer" and e.instance is not None
    ]
    out: dict[str, Any] = dict(measured)
    out["binder_chain"] = (measured["binder_chains"][0] if measured["binder_chains"] else "A")
    out["polymer_receptor_chains"] = poly_receptors
    out["non_polymer_receptor_chains"] = non_poly_receptors
    return out


def reconcile_state_structure(
    sm,
    *,
    dst_cif: Path,
    req_entities: Sequence[Mapping[str, Any]],
    rec_chains: Sequence[str],
    state_index: int,
    af3_search_index: Mapping[str, Any] | None,
    af3_seed: int,
    out_dir: Path,
    handoff_dir: Path,
    req_name: str,
    source_chain_map: Mapping[str, str] | None = None,
    ccd_lookup: Any = None,
) -> dict[str, Any]:
    """Delegate directly to unified `gx_bio_entity.reconcile_and_handoff`."""
    res = sm.reconcile_and_handoff(
        dst_cif,
        name=req_name,
        required_entities=req_entities,
        msa_index=af3_search_index or None,
        seed=effective_uint32_seed(af3_seed),
        ccd_lookup=ccd_lookup,
        out_dir=out_dir,
        handoff_dir=handoff_dir,
        state_index=state_index,
    )
    res["chain_mapping"]["receptor_chains"] = list(rec_chains)
    return res


def _state_identity_and_verdict(state_rec: Mapping[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Compute per-state chemical_identity and verdicts strictly from THAT state's reconciled facts.

    - `receptor_conservation_verdict` reads ONLY the receptor rows' own measurements, so a
      binder-only mismatch never falsely fails receptor conservation when all receptors are conserved.
    - Explicit contradictions -> confirmed=False, CONTRADICTED.
    - Unverified identity (no contradiction) -> confirmed=None, INSUFFICIENT_EVIDENCE.
    """
    st = state_rec or {}
    rec_rows = list(st.get("receptor_conservation") or ())
    has_receptors = bool(rec_rows)
    all_receptors_present = all(bool(rc.get("coordinate_present", True)) for rc in rec_rows)
    any_receptor_failed = any(
        bool(rc.get("coordinate_mismatch"))
        or (not rc.get("coordinate_present", True))
        or (rc.get("entity_kind") == "polymer" and rc.get("conserved") is False)
        for rc in rec_rows
    )
    any_receptor_unverified = any(bool(rc.get("identity_unverified")) for rc in rec_rows)
    if not has_receptors:
        rec_verdict = "N/A"
    elif any_receptor_failed:
        rec_verdict = "FAIL"
    elif any_receptor_unverified:
        rec_verdict = "UNASSESSED"
    else:
        rec_verdict = "PASS"

    mismatches = list(st.get("entity_mismatches") or ())
    unverified = list(st.get("entity_unverified") or ())

    if mismatches:
        chem = {
            "confirmed": False,
            "receptor_present": (all_receptors_present if has_receptors else None),
        }
        verdicts = {
            "overall_verdict": "CONTRADICTED",
            "chemical_identity_verdict": "CONTRADICTED",
            "receptor_conservation_verdict": rec_verdict,
            "passed_all": False,
            "rejection_reasons": mismatches,
        }
        return chem, verdicts

    if unverified:
        chem = {
            "confirmed": None,
            "receptor_present": (all_receptors_present if has_receptors else None),
        }
        verdicts = {
            "overall_verdict": "INSUFFICIENT_EVIDENCE",
            "chemical_identity_verdict": "UNASSESSED",
            "receptor_conservation_verdict": rec_verdict,
            "passed_all": False,
            "insufficient_evidence_reasons": unverified,
        }
        return chem, verdicts

    chem = {
        "confirmed": True,
        "receptor_present": (True if has_receptors else None),
    }
    return chem, None


def _build_state_scores_and_raw(
    st_metrics: Mapping[str, Any] | None,
    st_iface: Mapping[str, Any] | None,
    vrna: Mapping[str, Any] | None,
    capability_id: str,
) -> tuple[list[dict[str, Any]], dict[str, float | None]]:
    """Build `/4`-compliant `scores` and `raw_measurements` for ONE coordinate state plus
    sequence-level ViennaRNA 2D observations shared across states of the same design."""
    scores: list[dict[str, Any]] = []
    raw_meas: dict[str, float | None] = {}
    for k, v in (st_metrics or {}).items():
        if v is not None:
            is_distance = ("ipde" in k)
            scores.append({
                "metric": k,
                "value": float(v),
                "unit": "Å" if is_distance else "1",
                "capability": capability_id,
                "higher_is_better": not is_distance,
                "scope": {"self_assessment": True},
            })
            raw_meas[k] = float(v)
    if vrna:
        scores.append({
            "metric": "viennarna_mfe",
            "value": float(vrna["mfe_kcal_mol"]),
            "unit": "kcal/mol",
            "capability": capability_id,
            "higher_is_better": False,
        })
        raw_meas["mfe_kcal_mol"] = float(vrna["mfe_kcal_mol"])
        raw_meas["rnafold_helices_ge3bp"] = float(vrna["rnafold_helices_ge3bp"])
        raw_meas["rnafold_tail_5_nt"] = float(vrna["rnafold_tail_5_nt"])
        raw_meas["rnafold_tail_3_nt"] = float(vrna["rnafold_tail_3_nt"])
    if st_iface:
        raw_meas["heavy_atom_pairs_lt_5A"] = float(st_iface["heavy_atom_pairs_lt_5A"])
        raw_meas["cross_interface_severe_clashes"] = float(st_iface["cross_interface_severe_clashes"])
        if st_iface.get("min_heavy_atom_dist_A") is not None:
            raw_meas["min_interface_heavy_atom_dist_A"] = float(st_iface["min_heavy_atom_dist_A"])
    return scores, raw_meas


def _candidate_entity_issues(cand: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    mismatches: list[str] = []
    unverified: list[str] = []
    for st in cand.get("states") or ():
        s_idx = st.get("state_index", 0)
        for msg in st.get("entity_mismatches") or ():
            mismatches.append(f"state{s_idx}:{msg}")
        for msg in st.get("entity_unverified") or ():
            unverified.append(f"state{s_idx}:{msg}")
    return mismatches, unverified


def rank_candidates(candidates: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank candidates preserving 'measured 0 clashes' strictly ahead of 'unmeasured interface'."""
    def _rank_key(c: dict[str, Any]):
        mismatches, unverified = _candidate_entity_issues(c)
        issue_rank = 2 if mismatches else (1 if unverified else 0)
        iface = c.get("interface")
        raw_clashes = iface.get("cross_interface_severe_clashes") if isinstance(iface, Mapping) else None
        clash_rank = (0, int(raw_clashes)) if raw_clashes is not None else (1, 0)
        iptm = (c.get("boltz1_self_metrics") or {}).get("boltz1_self_iptm")
        conf = (c.get("boltz1_self_metrics") or {}).get("boltz1_self_confidence_score")
        mfe = (c.get("viennarna_2d") or {}).get("mfe_kcal_mol")
        return (
            issue_rank,
            clash_rank,
            -(float(iptm) if iptm is not None else -1.0),
            -(float(conf) if conf is not None else -1.0),
            float(mfe) if mfe is not None else 0.0,
        )

    ranked = sorted(candidates, key=_rank_key)
    for r_i, c in enumerate(ranked, start=1):
        c["rank"] = r_i
    return ranked


def flush_job_outputs(
    *,
    out_dir: Path,
    all_candidates: Sequence[dict[str, Any]],
    capability_id: str,
    summary_schema: str,
    mode: str,
    polymer_type: str,
    target_id: str,
    num_states: int,
    states_targets: Sequence[Sequence[tuple[str, str]]],
    verified_assets: Mapping[str, Mapping[str, Any]],
    request_sha: str,
    model_identity: Mapping[str, Any],
    msa_accounting_top: Mapping[str, Any],
    conditioning: Mapping[str, Any],
    settings: Mapping[str, Any],
    effective_seed: int,
    designs_requested: int,
    load_seconds: float,
    elapsed_seconds: float,
    parent_sha: str | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Atomically publish synchronized top-candidate artifacts, `design-summary.json`, and
    strict `gx.candidate_cohort/4` `candidate-cohort.json`."""
    ranked = rank_candidates(all_candidates)

    # Synchronize top-level artifacts from the single current top candidate (state 0);
    # remove any stale top-level request file that does not belong to `top`, keeping
    # every candidate's originals untouched in `structures/` and `handoff-requests/`.
    top = ranked[0] if ranked else None
    top_cif_dst = out_dir / "top-candidate.cif"
    top_af3_dst = out_dir / "af3-request.json"
    top_ptx_dst = out_dir / "protenix-request.json"
    if top is not None:
        top_cif_src = out_dir / str(top.get("structure_path") or "")
        if top.get("structure_path") and top_cif_src.is_file():
            shutil.copy2(top_cif_src, top_cif_dst)
        elif top_cif_dst.exists():
            top_cif_dst.unlink()
        st0_handoff = (top.get("states") or [{}])[0].get("handoff_requests") or {}
        af3_rel = st0_handoff.get("af3_path")
        if af3_rel and (out_dir / af3_rel).is_file():
            shutil.copy2(out_dir / af3_rel, top_af3_dst)
        elif top_af3_dst.exists():
            top_af3_dst.unlink()
        ptx_rel = st0_handoff.get("protenix_path")
        if ptx_rel and (out_dir / ptx_rel).is_file():
            shutil.copy2(out_dir / ptx_rel, top_ptx_dst)
        elif top_ptx_dst.exists():
            top_ptx_dst.unlink()
    else:
        for stale in (top_cif_dst, top_af3_dst, top_ptx_dst):
            if stale.exists():
                stale.unlink()

    iptms = [
        c["boltz1_self_metrics"]["boltz1_self_iptm"]
        for c in ranked
        if (c.get("boltz1_self_metrics") or {}).get("boltz1_self_iptm") is not None
    ]
    confs = [
        c["boltz1_self_metrics"]["boltz1_self_confidence_score"]
        for c in ranked
        if (c.get("boltz1_self_metrics") or {}).get("boltz1_self_confidence_score") is not None
    ]
    mfes = [
        c["viennarna_2d"]["mfe_kcal_mol"]
        for c in ranked
        if c.get("viennarna_2d") and c["viennarna_2d"].get("mfe_kcal_mol") is not None
    ]

    top_cm = top["chain_mapping"] if top else {"receptor_chains": [], "binder_chain": "A"}
    limitations = (
        "NACraft optimizes sequences via Boltz-1 distogram backpropagation and generates initial "
        "all-atom coordinates via Boltz-1 diffusion. Boltz-1 self-refold ipTM/pTM/confidence values "
        "are generator self-assessments (architecture_family='boltz1'), NOT orthogonal validation. "
        "Cross-architecture refolding with independent families (e.g. af3-fold@2 and protenix-v2-fold@1 / "
        "protenix-v2-fold-msa@1) is required to assess candidates independently."
    )

    summary_doc = {
        "schema": summary_schema,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "polymer_type": polymer_type,
        "checkpoint": {
            "boltz1_ckpt": verified_assets["checkpoint"]["filename"],
            "boltz1_ckpt_sha256": verified_assets["checkpoint"]["sha256"],
            "boltz1_ccd": verified_assets["ccd"]["filename"],
            "boltz1_ccd_sha256": verified_assets["ccd"]["sha256"],
        },
        "request_sha256": request_sha,
        "model_identity": dict(model_identity),
        "msa_accounting": dict(msa_accounting_top),
        "conditioning_applied": dict(conditioning),
        "settings": dict(settings),
        "denominators": {
            "designs_requested": int(designs_requested),
            "primary_designs_completed": sum(1 for c in ranked if c.get("candidate_source") == "nacraft_boltz1_opt"),
            "redesigned_candidates_completed": sum(1 for c in ranked if c.get("candidate_source") != "nacraft_boltz1_opt"),
            "total_candidates": len(ranked),
            "distinct_sequences": len({c["sequence"] for c in ranked if c.get("sequence")}),
            "states_per_candidate": int(num_states),
        },
        "best": (
            {
                "candidate_id": top["candidate_id"],
                "candidate_source": top["candidate_source"],
                "sequence": top["sequence"],
                "length": top["length"],
                "boltz1_self_metrics": top.get("boltz1_self_metrics"),
                "viennarna_2d": top.get("viennarna_2d"),
                "interface": top.get("interface"),
                "states": top.get("states"),
            }
            if top
            else None
        ),
        "summary_stats": {
            "max_boltz1_self_iptm": max(iptms) if iptms else None,
            "max_boltz1_self_confidence_score": max(confs) if confs else None,
            "best_mfe_kcal_mol": min(mfes) if mfes else None,
            "model_load_seconds": load_seconds,
        },
        "candidates": ranked,
        "elapsed_seconds": elapsed_seconds,
        "limitations": limitations,
    }
    write_json_atomic(out_dir / "design-summary.json", summary_doc)

    cohort_candidates: list[dict[str, Any]] = []
    for c in ranked:
        vrna = c.get("viennarna_2d")
        states_list = [st for st in (c.get("states") or ()) if isinstance(st, Mapping)]
        st0 = states_list[0] if states_list else None
        st0_metrics = (
            st0.get("boltz1_self_metrics")
            if (isinstance(st0, Mapping) and st0.get("boltz1_self_metrics") is not None)
            else c.get("boltz1_self_metrics")
        )
        st0_iface = (
            st0.get("interface")
            if (isinstance(st0, Mapping) and "interface" in st0)
            else c.get("interface")
        )
        scores, raw_meas = _build_state_scores_and_raw(st0_metrics, st0_iface, vrna, capability_id)
        st0_chem, st0_verdicts = _state_identity_and_verdict(st0)

        # Collect EVERY published coordinate file (mmCIF and optional PDB) across all states so
        # no published format in `structures/` is ever left unbound or gets opposite eligibility.
        coord_files: list[tuple[Mapping[str, Any], int, str, str, str, str]] = []
        for st in states_list:
            s_idx = int(st.get("state_index", 0))
            cif_path = str(st.get("structure_path") or "")
            cif_sha = str(st.get("structure_sha256") or "")
            if cif_path and cif_sha:
                coord_files.append((st, s_idx, "mmcif", cif_path, cif_sha, ""))
            pdb_path = str(st.get("pdb_path") or "")
            if pdb_path:
                pdb_sha = str(st.get("pdb_sha256") or "")
                if not pdb_sha and (out_dir / pdb_path).is_file():
                    pdb_sha = sha256_file(out_dir / pdb_path)
                if pdb_sha:
                    coord_files.append((st, s_idx, "pdb", pdb_path, pdb_sha, "_pdb"))

        is_multi_state = len(states_list) > 1
        st0_mid = (
            f"{c['candidate_id']}_state{st0.get('state_index', 0)}"
            if is_multi_state and st0 is not None
            else c["candidate_id"]
        )
        cand_entry: dict[str, Any] = {
            "candidate_id": c["candidate_id"],
            "member_id": st0_mid,
            "chemistry": "linear",
            "eval_role": "generation",
            "sequence": c["sequence"],
            "length": c["length"],
            "canonical_entity_key": c["sequence"],
            "binder_chain": "A",
            "designed_chains": ["A"],
            "chain_mapping": (st0.get("chain_mapping") if isinstance(st0, Mapping) and st0.get("chain_mapping") else c["chain_mapping"]),
            "structure": {
                "artifact_ref": c["structure_path"],
                "format": "mmcif",
                "sha256": c["structure_sha256"],
                "derived_from_parent": parent_sha is not None,
                "parent_structure_sha256": parent_sha,
            },
            "chemical_identity": st0_chem,
            "lineage_chain": c["lineage_chain"],
            "provenance_routes": c["provenance_routes"],
            "scores": scores,
            "raw_measurements": raw_meas,
        }
        if st0_verdicts is not None:
            cand_entry["verdicts"] = st0_verdicts
        if c.get("valid_backbone_fraction") is not None:
            cand_entry["valid_backbone_fraction"] = c["valid_backbone_fraction"]
        if c.get("valid_sidechain_atom_fraction") is not None:
            cand_entry["valid_sidechain_atom_fraction"] = c["valid_sidechain_atom_fraction"]

        # Keep ONE top-level candidate per design (candidate count & ranking count once) while
        # binding EVERY published coordinate file (every state, CIF + PDB) with its own SHA and
        # verdict, sharing ONE evaluation_id per state and writing each evaluation's readings ONCE
        # (format aliases and same-evaluation members omit raw_measurements/scores, never `{}`).
        if len(coord_files) > 1:
            cand_entry["evaluation_id"] = st0_mid
            eval_reading_written: set[str] = {st0_mid}
            cm_members: list[dict[str, Any]] = []
            for st, s_idx, fmt, file_rel, file_sha, suffix in coord_files:
                eval_id = f"{c['candidate_id']}_state{s_idx}" if is_multi_state else c["candidate_id"]
                m_id = f"{eval_id}{suffix}"
                st_chem, st_verdicts = _state_identity_and_verdict(st)
                st_metrics = (
                    st.get("boltz1_self_metrics")
                    if st.get("boltz1_self_metrics") is not None
                    else (c.get("boltz1_self_metrics") if st is st0 else {})
                )
                st_iface = (
                    st.get("interface")
                    if "interface" in st
                    else (c.get("interface") if st is st0 else None)
                )
                m_entry: dict[str, Any] = {
                    "member_id": m_id,
                    "evaluation_id": eval_id,
                    "conformer_structure_sha256": file_sha,
                    "canonical_entity_key": c["sequence"],
                    "sequence": c["sequence"],
                    "structure": {
                        "artifact_ref": file_rel,
                        "format": fmt,
                        "sha256": file_sha,
                    },
                    "chain_mapping": st.get("chain_mapping") or c["chain_mapping"],
                    "chemical_identity": st_chem,
                    "evaluation_lineage": {
                        "evaluation_id": eval_id,
                        "stage": "generation",
                        "canonical_entity_key": c["sequence"],
                        "member_id": m_id,
                        "conformer_structure_sha256": file_sha,
                    },
                    "topology_evidence": {
                        "input_closure_requirement": {
                            "chemistry": "linear",
                            "cyclic_requested": False,
                            "source": capability_id,
                        },
                        "raw_model_connectivity": {
                            "present": False,
                            "declared_connections": 0,
                            "connection_ids": [],
                            "inspected_before_gx_annotation": True,
                            "source_artifact": file_rel or f"{m_id}.{fmt}",
                            "raw_structure_sha256": file_sha or None,
                            "annotated_structure_sha256": file_sha or None,
                        },
                        "gx_added_annotation": {
                            "appended": False,
                            "counts_as_independent_evidence": False,
                            "reason": "linear_polymer_no_cyclic_closure",
                        },
                        "coordinate_measured_closure": {
                            "atom_pair": None,
                            "raw_bond_length_angstrom": None,
                            "accepted_range_angstrom": None,
                            "in_range": False,
                        },
                    },
                    "lineage_chain": c["lineage_chain"],
                }
                if eval_id not in eval_reading_written:
                    st_scores, st_raw_meas = _build_state_scores_and_raw(st_metrics, st_iface, vrna, capability_id)
                    m_entry["scores"] = st_scores
                    m_entry["raw_measurements"] = st_raw_meas
                    eval_reading_written.add(eval_id)
                if st_verdicts is not None:
                    m_entry["verdicts"] = st_verdicts
                if st.get("valid_backbone_fraction") is not None:
                    m_entry["valid_backbone_fraction"] = st["valid_backbone_fraction"]
                if st.get("valid_sidechain_atom_fraction") is not None:
                    m_entry["valid_sidechain_atom_fraction"] = st["valid_sidechain_atom_fraction"]
                cm_members.append(m_entry)
            cand_entry["conformer_members"] = cm_members

        cohort_candidates.append(cand_entry)

    cohort_doc = {
        "schema": COHORT_SCHEMA,
        "cohort_id": f"{capability_id.split('@')[0]}-{mode}-s{effective_seed}",
        "target_id": target_id,
        "eval_role": "generation",
        "chain_mapping": top_cm,
        "produced_by": {
            "capability": capability_id,
            "env_id": "gx-nacraft",
            "model_identity": dict(model_identity),
            "randomness": {
                "mode": "seeded",
                "seed": int(effective_seed),
            },
        },
        "conditioning_applied": dict(conditioning),
        "denominators": {
            "generated": len(cohort_candidates),
            "distinct_entities": len({c["sequence"] for c in cohort_candidates if c.get("sequence")}),
            "evaluated": len(cohort_candidates),
            "passed": 0,
            "designs_requested": int(designs_requested),
        },
        "candidates": cohort_candidates,
        "limitations": limitations,
    }
    write_json_atomic(out_dir / "candidate-cohort.json", cohort_doc)
    return summary_doc, cohort_doc


def _extract_boltz_metrics(output: Mapping[str, Any], sample_idx: int) -> dict[str, float | None]:
    def _pick(key: str) -> float | None:
        val = output.get(key)
        if val is None:
            return None
        try:
            arr = val.detach().cpu().tolist()
        except Exception:
            arr = val
        if isinstance(arr, list):
            if 0 <= sample_idx < len(arr):
                return round(float(arr[sample_idx]), 4)
            return round(float(arr[0]), 4) if arr else None
        try:
            return round(float(arr), 4)
        except Exception:
            return None

    return {
        "boltz1_self_confidence_score": _pick("confidence_score"),
        "boltz1_self_ptm": _pick("ptm"),
        "boltz1_self_iptm": _pick("iptm"),
        "boltz1_self_complex_plddt": _pick("complex_plddt"),
        "boltz1_self_complex_iplddt": _pick("complex_iplddt"),
        "boltz1_self_complex_ipde": _pick("complex_ipde"),
    }


def _select_best_sample(output: Mapping[str, Any], n_samples: int) -> int:
    for key in ("confidence_score", "iptm", "ptm"):
        val = output.get(key)
        if val is not None:
            try:
                arr = [float(x) for x in val.detach().cpu().tolist()]
                if len(arr) >= n_samples and n_samples > 0:
                    return max(range(n_samples), key=lambda i: arr[i])
            except Exception:
                pass
    return 0


def _run_seeded_tied_lmpnn(
    nacraft_pkg_dir: Path,
    *,
    design_dir: Path,
    state_results: list[tuple[dict, list, int]],
    num_seqs: int,
    motif_indices: list[int] | None,
    temperature: float,
    seed: int,
) -> tuple[list[str], str, dict[int, int]]:
    """Invoke NACraft's tied LigandMPNN helper with an explicit positive seed (never seed=0)."""
    from utils import tied_lmpnn as tl  # type: ignore[import-not-found]
    from LigandMPNN.run import main as lmpnn_main  # type: ignore[import-not-found]

    best_idx_by_state = {s_idx: tl._select_best_sample_idx(out) for out, _, s_idx in state_results}
    pdb_paths_by_state: dict[int, str] = {}
    for s_idx, best_j in best_idx_by_state.items():
        p = tl._existing_best_pdb_path(str(design_dir), s_idx, best_j)
        if not os.path.exists(p):
            p = tl._existing_best_pdb_path(str(design_dir), s_idx, 0)
        pdb_paths_by_state[s_idx] = p

    lmpnn_dir = design_dir / "lmpnn"
    composite_pdb = lmpnn_dir / "composite.pdb"
    composite_path, binder_chain_map, binder_len = tl._build_composite_pdb(pdb_paths_by_state, str(composite_pdb))
    model_type = tl._detect_model_type(composite_path)
    fixed_residues = tl._get_fixed_residues_union(composite_path, binder_chain_map, model_type, cutoff=6.0)
    if motif_indices:
        motif_tokens = [f"{ch}{i + 1}" for ch in binder_chain_map.values() for i in motif_indices]
        fixed_residues = (fixed_residues + " " + " ".join(motif_tokens)).strip()
    sym_res, sym_wts = tl._make_symmetry_groups(binder_chain_map, binder_len)
    chains_to_design = ",".join(binder_chain_map[k] for k in sorted(binder_chain_map))

    params_dir = nacraft_pkg_dir / "LigandMPNN" / "model_params"
    cfg = SimpleNamespace(
        model_type=model_type,
        checkpoint_protein_mpnn=str(params_dir / "proteinmpnn_v_48_020.pt"),
        checkpoint_ligand_mpnn=str(params_dir / "ligandmpnn_v_32_010_25.pt"),
        checkpoint_soluble_mpnn=str(params_dir / "solublempnn_v_48_020.pt"),
        pdb_path=composite_path,
        pdb_path_multi="",
        fixed_residues=fixed_residues,
        fixed_residues_multi="",
        redesigned_residues="",
        redesigned_residues_multi="",
        bias_AA="",
        bias_AA_per_residue="",
        bias_AA_per_residue_multi="",
        omit_AA="",
        omit_AA_per_residue="",
        omit_AA_per_residue_multi="",
        symmetry_residues=sym_res,
        symmetry_weights=sym_wts,
        homo_oligomer=0,
        out_folder=str(lmpnn_dir),
        file_ending="",
        zero_indexed=0,
        seed=effective_uint32_seed(seed),
        batch_size=1,
        number_of_batches=int(num_seqs),
        temperature=float(temperature),
        save_stats=0,
        ligand_mpnn_use_atom_context=1,
        ligand_mpnn_cutoff_for_score=8.0,
        ligand_mpnn_use_side_chain_context=0,
        chains_to_design=chains_to_design,
        parse_these_chains_only="",
        transmembrane_buried="",
        transmembrane_interface="",
        global_transmembrane_label=0,
        parse_atoms_with_zero_occupancy=0,
        verbose=0,
        fasta_seq_separation=":",
        dont_write_backbones=0,
    )
    lmpnn_main(cfg)
    fasta_path = lmpnn_dir / "seqs" / f"{composite_pdb.stem}.fa"
    seqs = tl._parse_fasta(str(fasta_path)) if fasta_path.is_file() else []
    return seqs, str(fasta_path), best_idx_by_state


def _af3_request_msa_accounting(af3_req: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(af3_req, Mapping):
        return []
    rows: list[dict[str, Any]] = []
    for entry in af3_req.get("sequences") or ():
        if not isinstance(entry, Mapping) or len(entry) != 1:
            continue
        kind = next(iter(entry))
        body = entry[kind]
        cid = body.get("id")
        if kind == "protein":
            unpaired = str(body.get("unpairedMsa") or "")
            paired = str(body.get("pairedMsa") or "")
            rows.append({
                "chain_id": cid,
                "kind": kind,
                "unpaired_msa_depth": sum(1 for ln in unpaired.splitlines() if ln.startswith(">")) if unpaired else 0,
                "paired_msa_depth": sum(1 for ln in paired.splitlines() if ln.startswith(">")) if paired else 0,
                "template_count": len(body.get("templates") or []),
            })
        elif kind == "rna":
            unpaired = str(body.get("unpairedMsa") or "")
            rows.append({
                "chain_id": cid,
                "kind": kind,
                "unpaired_msa_depth": sum(1 for ln in unpaired.splitlines() if ln.startswith(">")) if unpaired else 0,
            })
        else:
            rows.append({"chain_id": cid, "kind": kind})
    return rows


def run_nacraft_job(
    *,
    capability_id: str,
    summary_schema: str,
    polymer_type: str,
    args,
) -> int:
    sm = load_gx_struct_math(args.structure_lib)
    t0 = time.time()

    args.out.mkdir(parents=True, exist_ok=True)
    structures_dir = args.out / "structures"
    structures_dir.mkdir(parents=True, exist_ok=True)
    traces_dir = args.out / "traces"
    traces_dir.mkdir(parents=True, exist_ok=True)
    handoff_dir = args.out / "handoff-requests"
    handoff_dir.mkdir(parents=True, exist_ok=True)
    log_path = args.out / "upstream-run.log"

    # 1. Verify Boltz-1 assets strictly offline before touching GPU
    verified_assets = verify_boltz1_assets(args.weights_dir)
    nacraft_pkg_dir = args.nacraft_repo / "NACraft"
    boltz_src_dir = nacraft_pkg_dir / "boltz" / "src"
    if not (nacraft_pkg_dir / "designer.py").is_file() or not (boltz_src_dir / "boltz" / "model" / "model.py").is_file():
        raise FileNotFoundError(f"NACraft repository incomplete at {args.nacraft_repo}")

    if args.redesign_seqs > 0 and polymer_type in ("rna", "dna"):
        nampnn_ckpt = nacraft_pkg_dir / "NA-MPNN" / "models" / "design_model" / "s_19137.pt"
        if not nampnn_ckpt.is_file():
            raise FileNotFoundError(f"NA-MPNN checkpoint absent: {nampnn_ckpt}")
        if sha256_file(nampnn_ckpt) != NAMPNN_CKPT_SHA256:
            raise ValueError(f"NA-MPNN checkpoint SHA-256 mismatch at {nampnn_ckpt}")

    os.environ["NACRAFT_BOLTZ_CACHE"] = str(args.weights_dir.resolve())
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("WANDB_MODE", "disabled")
    os.environ.setdefault("MPLBACKEND", "Agg")
    for p in (str(nacraft_pkg_dir), str(boltz_src_dir)):
        if p not in sys.path:
            sys.path.insert(0, p)

    # 2. Resolve inputs, TargetSpec, and state entity lists
    spec_doc, spec_chains, spec_hotspots, spec_target_id = load_target_spec(sm, args.target_spec)
    parent_sha = sha256_file(args.structure) if (args.structure is not None and args.structure.is_file()) else None

    state0_targets = parse_entity_spec_list(args.target_entities)
    source_chain_map: dict[str, str] = {}
    state0_source_entities: list[dict[str, Any]] = []
    if not state0_targets and args.mode != "motif_scaffold":
        if args.structure is None or not args.structure.is_file():
            raise ValueError("Supply either --structure or --target-entities")
        state0_targets, source_chain_map, state0_source_entities = extract_target_instances_from_structure(
            sm,
            args.structure,
            target_chain=args.target_chain,
            target_chains=spec_chains,
            target_spec=spec_doc,
        )

    state1_targets = parse_entity_spec_list(args.negative_target_entities)
    states_targets: list[list[tuple[str, str]]] = [state0_targets]
    if args.mode in ("target_selective", "conf_change"):
        if not state1_targets:
            raise ValueError(f"mode={args.mode} requires --negative-target-entities")
        states_targets.append(state1_targets)

    num_states = len(states_targets)
    contact_loss_enabled = parse_bool(args.contact_loss)
    early_stopping = parse_bool(args.early_stopping)
    init_seq = args.init_seq.strip().upper() or None
    effective_base_seed = effective_uint32_seed(int(args.seed), salt="base")

    # 3. Build NACraft loss configuration (explicit chain-level asym_id semantics)
    losses_cfg: list[dict[str, Any]] = []
    if state0_targets:
        l0: dict[str, Any] = {"type": "LigandContactLoss", "state": 0, "strength": float(args.contact_strength)}
        if args.contact_target_asym_id > 0:
            l0["idx"] = int(args.contact_target_asym_id)
        losses_cfg.append(l0)
    if args.mode == "target_selective":
        l1: dict[str, Any] = {"type": "AntiLigandContactLoss", "state": 1, "strength": float(args.anti_contact_strength)}
        if args.anti_contact_target_asym_id > 0:
            l1["idx"] = int(args.anti_contact_target_asym_id)
        losses_cfg.append(l1)
    elif args.mode == "conf_change":
        if state1_targets:
            l1_c: dict[str, Any] = {"type": "LigandContactLoss", "state": 1, "strength": float(args.contact_strength)}
            if args.anti_contact_target_asym_id > 0:
                l1_c["idx"] = int(args.anti_contact_target_asym_id)
            losses_cfg.append(l1_c)
        losses_cfg.append({"type": "ConfChangeLoss", "state": [0, 1], "strength": float(getattr(args, "conf_change_strength", 1.0))})
    if args.mode == "similarity_guided":
        losses_cfg.append({
            "type": "SequenceSimilarityLoss",
            "state": 0,
            "target_sequence": init_seq,
            "strength": float(args.similarity_strength),
        })
    if float(args.radius_gyr_strength) > 0.0:
        for s_idx in range(num_states):
            losses_cfg.append({"type": "RadiusOfGyrationLoss", "state": s_idx, "strength": float(args.radius_gyr_strength)})
    if polymer_type == "protein":
        if float(getattr(args, "helix_bias_strength", 0.0)) > 0.0:
            losses_cfg.append({"type": "HelixBiasLoss", "state": 0, "strength": float(args.helix_bias_strength)})
        if float(getattr(args, "sheet_bias_strength", 0.0)) > 0.0:
            losses_cfg.append({"type": "SheetBiasLoss", "state": 0, "strength": float(args.sheet_bias_strength)})

    # Build bound-target list once so MSA staging honors source_chain_id renames & detects collisions
    bound_target_specs: list[dict[str, Any]] = []
    for s_idx, st_targets in enumerate(states_targets):
        req_preview, _ = build_state_required_entities(
            state_index=s_idx,
            binder_polymer_type=polymer_type,
            binder_sequence="A",
            state_targets=st_targets,
            source_chain_map=(source_chain_map if s_idx == 0 else None),
            source_entities=(state0_source_entities if s_idx == 0 else None),
        )
        bound_target_specs.extend(e for e in req_preview if e.get("role") == "receptor")

    # 4. Stage optional MSA search features & run NACraft inside a writable temporary workspace
    with tempfile.TemporaryDirectory(prefix="gx-nacraft-") as tmp_str:
        tmp_dir = Path(tmp_str)
        af3_search_index, nacraft_presearch_lookup, msa_stage_meta = stage_msa_presearch(
            sm,
            args.msa_data,
            tmp_dir,
            bound_targets=bound_target_specs,
        )

        # Support motif_scaffold with absolute/temp motif PDB without touching read-only code tree
        motif_names: list[str] = []
        motif_workdir = tmp_dir / "motif_work"
        if args.mode == "motif_scaffold":
            if args.structure is None or not args.structure.is_file():
                raise ValueError("mode=motif_scaffold requires --structure pointing to a motif PDB/mmCIF")
            (motif_workdir / "motifs").mkdir(parents=True, exist_ok=True)
            motif_pdb = motif_workdir / "motifs" / "input_motif.pdb"
            if args.structure.suffix.lower() in (".cif", ".mmcif"):
                import gemmi
                gemmi.read_structure(str(args.structure)).write_pdb(str(motif_pdb))
            else:
                shutil.copy2(args.structure, motif_pdb)
            motif_names = ["input_motif"]
            losses_cfg.append(build_motif_loss_cfg(0, state=0))

        nacraft_cfg: dict[str, Any] = {
            "polymer_type": polymer_type,
            "predictor": "boltz",
            "num_states": num_states,
            "length": int(args.length),
            "motifs": motif_names,
            "contact_loss": contact_loss_enabled,
            "states": [[f"{mt}:{val}" for mt, val in st] for st in states_targets],
            "losses": losses_cfg,
            "af3": {
                "boltz_msa_cache_dir": str(tmp_dir / "boltz_msa_cache"),
            },
        }
        if nacraft_presearch_lookup:
            nacraft_cfg["af3"]["presearch_lookup"] = nacraft_presearch_lookup

        import numpy as np
        import torch
        from boltz.model.layers import initialize as _boltz_init  # type: ignore[import-not-found]

        def _fast_trunc_normal_init_(weights, scale=1.0, fan="fan_in"):
            f = _boltz_init._calculate_fan(weights.shape, fan)
            std = math.sqrt(scale / max(1, f)) / 0.87962566103423978
            with torch.no_grad():
                torch.nn.init.trunc_normal_(weights, mean=0.0, std=std, a=-2.0 * std, b=2.0 * std)

        _boltz_init.trunc_normal_init_ = _fast_trunc_normal_init_

        import designer as designer_mod  # type: ignore[import-not-found]
        import main as nacraft_main  # type: ignore[import-not-found]
        from utils import mydesign_utils  # type: ignore[import-not-found]
        from utils.na_mpnn_utils import perform_tied_nampnn_redesign  # type: ignore[import-not-found]

        log_lines: list[str] = [
            f"# capability: {capability_id}",
            f"# mode: {args.mode} polymer_type: {polymer_type} num_states: {num_states} num_designs: {args.num_designs}",
            f"# boltz1_ckpt_sha256: {verified_assets['checkpoint']['sha256']}",
            f"# boltz1_ccd_sha256: {verified_assets['ccd']['sha256']}",
            f"# msa_data_supplied: {msa_stage_meta['supplied']} converted_for_boltz: {msa_stage_meta.get('protein_msa_sequences_converted', 0)}",
        ]
        log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

        t_load0 = time.perf_counter()
        boltz_model = nacraft_main._init_boltz(recycles=int(args.recycles))
        load_seconds = round(time.perf_counter() - t_load0, 3)
        log_lines.append(f"[boltz1] loaded checkpoint in {load_seconds}s")
        log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

        target_id = spec_target_id or (args.structure.stem if args.structure is not None else f"nacraft-{polymer_type}-{args.mode}")
        request_digest_src = json.dumps(
            {
                "capability": capability_id,
                "mode": args.mode,
                "polymer_type": polymer_type,
                "length": int(args.length),
                "states": nacraft_cfg["states"],
                "losses": losses_cfg,
                "parent_sha": parent_sha,
                "msa_sha": msa_stage_meta.get("source_sha256"),
                "seed": int(args.seed),
            },
            sort_keys=True,
        )
        request_sha = hashlib.sha256(request_digest_src.encode("utf-8")).hexdigest()

        model_identity = {
            "model": "nacraft",
            "architecture_family": "boltz1",
            "stage_role": "generation",
            "boltz_version": "0.4.1-nacraft",
            "checkpoint_filename": verified_assets["checkpoint"]["filename"],
            "checkpoint_sha256": verified_assets["checkpoint"]["sha256"],
            "ccd_sha256": verified_assets["ccd"]["sha256"],
        }
        base_lineage = sm.append_lineage_chain(
            None,
            {
                "capability": capability_id,
                "model_identity": model_identity,
                "weights_sha256": verified_assets["checkpoint"]["sha256"],
            },
        )

        boltz_model_read_batches: list[dict[str, Any]] = []

        def _run_get_final_structs_observed(designer_obj, *, samples: int, label: str, set_seq: str | None = None):
            orig_d_gb = designer_mod.get_batch
            orig_u_gb = mydesign_utils.get_batch
            batch_reads: list[dict[str, Any]] = []

            def _wrapped_get_batch(target, *gb_args, **gb_kwargs):
                chains_seen: list[dict[str, Any]] = []
                for ch in getattr(getattr(target, "record", None), "chains", ()) or ():
                    mid = getattr(ch, "msa_id", -1)
                    loaded_file = (mid != -1 and isinstance(mid, (str, os.PathLike)) and os.path.isfile(str(mid)))
                    chains_seen.append({
                        "chain_id": getattr(ch, "chain_id", None),
                        "chain_name": getattr(ch, "chain_name", None),
                        "msa_loaded": loaded_file,
                        "msa_id_present": (mid != -1),
                    })
                batch, structure = orig_u_gb(target, *gb_args, **gb_kwargs)
                msa_tensor = batch.get("msa") if isinstance(batch, Mapping) else None
                msa_depth = int(msa_tensor.shape[0]) if (msa_tensor is not None and hasattr(msa_tensor, "shape") and len(msa_tensor.shape) >= 2) else 1
                batch_reads.append({
                    "label": label,
                    "chains": chains_seen,
                    "any_chain_loaded_msa": any(c["msa_loaded"] for c in chains_seen),
                    "batch_msa_rows": msa_depth,
                })
                return batch, structure

            designer_mod.get_batch = _wrapped_get_batch
            mydesign_utils.get_batch = _wrapped_get_batch
            try:
                if set_seq is not None:
                    res = designer_obj.get_final_structs(boltz_model, samples=samples, set_seq=set_seq)
                else:
                    res = designer_obj.get_final_structs(boltz_model, samples=samples)
            finally:
                designer_mod.get_batch = orig_d_gb
                mydesign_utils.get_batch = orig_u_gb
            boltz_model_read_batches.extend(batch_reads)
            return res

        def _build_msa_accounting() -> dict[str, Any]:
            any_read: bool | None = (
                any(b.get("any_chain_loaded_msa") for b in boltz_model_read_batches)
                if boltz_model_read_batches
                else None
            )
            return {
                "msa_data_artifact_supplied": msa_stage_meta["supplied"],
                "msa_data_sha256": msa_stage_meta.get("source_sha256"),
                "supplied_diagnostics": {
                    "supplied_entries": msa_stage_meta.get("supplied_entries", 0),
                    "invalid_entries": msa_stage_meta.get("invalid_entries", []),
                    "ambiguous_sequences": msa_stage_meta.get("ambiguous_sequences", []),
                },
                "optimization_stage": {
                    "used_msa": False,
                    "reason": "NACraft Boltz-1 distogram optimization runs in single-sequence mode.",
                },
                "boltz1_post_refold": {
                    "converted_for_presearch": msa_stage_meta.get("converted_for_boltz_presearch", []),
                    "skipped_for_presearch": msa_stage_meta.get("skipped_for_boltz_presearch", []),
                    "model_actually_read_msa": any_read,
                    "model_read_batches": list(boltz_model_read_batches),
                },
                "downstream_handoff_note": (
                    "AF3 requests resolve per-chain (source_chain_id, chain_id, sequence) MSAs/templates from "
                    "supplied msa_data (empty otherwise; rejecting query-mismatched or ambiguous same-sequence MSAs). "
                    "Protenix requests carry explicit chain IDs; use protenix-v2-fold-msa@1 or "
                    "protenix-20250630-fold-msa@2 with unpaired_msa.a3m when MSA-enabled Protenix is desired."
                ),
            }

        all_candidates: list[dict[str, Any]] = []
        design_seeds_used: list[dict[str, Any]] = []
        redesign_seeds_used: list[dict[str, Any]] = []

        conditioning = {
            "mode": args.mode,
            "polymer_type": polymer_type,
            "length": int(args.length),
            "num_states": num_states,
            "states_target_types": [[mt for mt, _ in st] for st in states_targets],
            "contact_loss_granularity": "chain_level_asym_id",
            "contact_target_asym_id": int(args.contact_target_asym_id) if args.contact_target_asym_id > 0 else "all_non_binder_chains",
            "anti_contact_target_asym_id": int(args.anti_contact_target_asym_id) if args.anti_contact_target_asym_id > 0 else (
                "all_non_binder_chains" if args.mode == "target_selective" else None
            ),
            "target_spec_hotspots_supplied": len(spec_hotspots),
            "target_spec_hotspots_applied_to_gradient": False,
            "target_spec_hotspots_note": (
                "Upstream NACraft LigandContactLoss operates at chain (asym_id) granularity; "
                "supplied TargetSpec hotspots are NOT applied as residue-level gradient constraints."
                if spec_hotspots
                else None
            ),
            "init_seq_supplied": bool(init_seq),
            "parent_structure_sha256": parent_sha,
        }

        def _flush_progress() -> None:
            flush_job_outputs(
                out_dir=args.out,
                all_candidates=all_candidates,
                capability_id=capability_id,
                summary_schema=summary_schema,
                mode=args.mode,
                polymer_type=polymer_type,
                target_id=target_id,
                num_states=num_states,
                states_targets=states_targets,
                verified_assets=verified_assets,
                request_sha=request_sha,
                model_identity=model_identity,
                msa_accounting_top=_build_msa_accounting(),
                conditioning=conditioning,
                settings={
                    "length": int(args.length),
                    "num_states": num_states,
                    "num_designs": int(args.num_designs),
                    "refold_samples": int(args.refold_samples),
                    "redesign_seqs": int(args.redesign_seqs),
                    "redesign_temperature": float(args.redesign_temperature),
                    "early_stopping": early_stopping,
                    "recycles": int(args.recycles),
                    "seed": int(args.seed),
                    "effective_base_seed": effective_base_seed,
                    "design_seeds_used": list(design_seeds_used),
                    "redesign_seeds_used": list(redesign_seeds_used),
                    "losses": losses_cfg,
                },
                effective_seed=effective_base_seed,
                designs_requested=int(args.num_designs),
                load_seconds=load_seconds,
                elapsed_seconds=round(time.time() - t0, 3),
                parent_sha=parent_sha,
            )

        def _register_candidate_from_structs(
            *,
            candidate_id: str,
            candidate_source: str,
            seq: str,
            structs: list[tuple[dict, list, int]],
            raw_dir: Path,
            prefix: str,
            lineage_chain: list[dict[str, Any]],
            provenance_routes: list[dict[str, Any]],
            design_seed: int,
            parent_state_structures: list[dict[str, Any]] | None = None,
            trace_rel: str | None = None,
        ) -> dict[str, Any]:
            state_records: list[dict[str, Any]] = []
            primary_cif_rel = ""
            primary_cif_sha = ""
            primary_cm: dict[str, Any] = {"receptor_chains": [], "binder_chain": "A"}
            primary_iface = None
            primary_metrics: dict[str, float | None] = {}
            primary_bb_frac = None
            primary_sc_frac = None

            for out_dict, struct_list, s_idx in structs:
                best_j = _select_best_sample(out_dict, len(struct_list))
                src_cif = raw_dir / f"{prefix}state{s_idx}_sample{best_j}.cif"
                src_pdb = raw_dir / f"{prefix}state{s_idx}_sample{best_j}.pdb"
                if not src_cif.is_file():
                    raise FileNotFoundError(f"Expected Boltz-1 output CIF missing: {src_cif}")

                dst_cif = structures_dir / f"{candidate_id}_state{s_idx}.cif"
                shutil.copy2(src_cif, dst_cif)
                dst_pdb = structures_dir / f"{candidate_id}_state{s_idx}.pdb"
                if src_pdb.is_file():
                    shutil.copy2(src_pdb, dst_pdb)

                req_entities, rec_chains = build_state_required_entities(
                    state_index=s_idx,
                    binder_polymer_type=polymer_type,
                    binder_sequence=seq,
                    state_targets=states_targets[s_idx],
                    source_chain_map=(source_chain_map if s_idx == 0 else None),
                    source_entities=(state0_source_entities if s_idx == 0 else None),
                )
                req_name = f"{candidate_id}_state{s_idx}"
                reconciled = reconcile_state_structure(
                    sm,
                    dst_cif=dst_cif,
                    req_entities=req_entities,
                    rec_chains=rec_chains,
                    state_index=s_idx,
                    af3_search_index=af3_search_index,
                    af3_seed=design_seed,
                    out_dir=args.out,
                    handoff_dir=handoff_dir,
                    req_name=req_name,
                    source_chain_map=(source_chain_map if s_idx == 0 else None),
                )

                st_metrics = _extract_boltz_metrics(out_dict, best_j)
                cif_rel = str(dst_cif.relative_to(args.out))
                cif_sha = sha256_file(dst_cif)
                pdb_rel = str(dst_pdb.relative_to(args.out)) if dst_pdb.is_file() else None
                pdb_sha = sha256_file(dst_pdb) if dst_pdb.is_file() else None

                state_records.append({
                    "state_index": s_idx,
                    "best_sample_index": best_j,
                    "samples_generated": len(struct_list),
                    "structure_path": cif_rel,
                    "structure_sha256": cif_sha,
                    "pdb_path": pdb_rel,
                    "pdb_sha256": pdb_sha,
                    "chain_mapping": reconciled["chain_mapping"],
                    "required_entities": reconciled["chain_manifest"],
                    "receptor_conservation": reconciled["receptor_conservation"],
                    "entity_mismatches": reconciled["entity_mismatches"],
                    "entity_unverified": reconciled["entity_unverified"],
                    "boltz1_self_metrics": st_metrics,
                    "interface": reconciled["interface"],
                    "valid_backbone_fraction": reconciled["valid_backbone_fraction"],
                    "valid_sidechain_atom_fraction": reconciled["valid_sidechain_atom_fraction"],
                    "handoff_requests": reconciled["handoff_requests"],
                })

                if s_idx == 0:
                    primary_cif_rel = cif_rel
                    primary_cif_sha = cif_sha
                    primary_cm = reconciled["chain_mapping"]
                    primary_iface = reconciled["interface"]
                    primary_metrics = st_metrics
                    primary_bb_frac = reconciled["valid_backbone_fraction"]
                    primary_sc_frac = reconciled["valid_sidechain_atom_fraction"]

            vrna = viennarna_2d_observations(seq, polymer_type)
            return {
                "candidate_id": candidate_id,
                "candidate_source": candidate_source,
                "seed": design_seed,
                "sequence": seq,
                "length": len(seq),
                "structure_path": primary_cif_rel,
                "structure_sha256": primary_cif_sha,
                "trace_path": trace_rel,
                "chain_mapping": primary_cm,
                "boltz1_self_metrics": primary_metrics,
                "interface": primary_iface,
                "viennarna_2d": vrna,
                "states": state_records,
                "lineage_chain": lineage_chain,
                "provenance_routes": provenance_routes,
                "parent_state_structures": parent_state_structures,
                "valid_backbone_fraction": primary_bb_frac,
                "valid_sidechain_atom_fraction": primary_sc_frac,
            }

        # 5. Execute requested designs (single Boltz-1 load, incremental atomic flush per design)
        orig_cwd = os.getcwd()
        try:
            for d in range(int(args.num_designs)):
                design_seed = effective_uint32_seed(int(args.seed) + d, salt=f"design:{d}")
                design_seeds_used.append({"design_index": d, "requested_seed": int(args.seed) + d, "effective_seed": design_seed})
                random.seed(design_seed)
                np.random.seed(design_seed)
                torch.manual_seed(design_seed)
                if torch.cuda.is_available():
                    torch.cuda.manual_seed_all(design_seed)

                if motif_names:
                    os.chdir(str(motif_workdir))

                designer, _, _ = nacraft_main.build_designer(
                    nacraft_cfg,
                    length_override=int(args.length),
                    visualize=False,
                    init_seq=init_seq,
                )

                raw_design_dir = tmp_dir / f"design{d}"
                raw_design_dir.mkdir(parents=True, exist_ok=True)
                t_d0 = time.perf_counter()
                designer.optimize(
                    boltz_model,
                    verbose=False,
                    debug=False,
                    trace_dir=str(raw_design_dir),
                    early_stopping=early_stopping,
                )
                opt_sec = round(time.perf_counter() - t_d0, 2)
                opt_seq = designer.get_seq()

                t_r0 = time.perf_counter()
                structs = _run_get_final_structs_observed(
                    designer,
                    samples=int(args.refold_samples),
                    label=f"design_{d}",
                )
                mydesign_utils.save_structs(structs, str(raw_design_dir))
                refold_sec = round(time.perf_counter() - t_r0, 2)

                trace_src = raw_design_dir / "optimization_trace.tsv"
                trace_rel: str | None = None
                if trace_src.is_file():
                    trace_dst = traces_dir / f"design_{d}_optimization_trace.tsv"
                    shutil.copy2(trace_src, trace_dst)
                    trace_rel = str(trace_dst.relative_to(args.out))

                cand_id = f"design_{d}"
                cand = _register_candidate_from_structs(
                    candidate_id=cand_id,
                    candidate_source="nacraft_boltz1_opt",
                    seq=opt_seq,
                    structs=structs,
                    raw_dir=raw_design_dir,
                    prefix="",
                    lineage_chain=list(base_lineage),
                    provenance_routes=[{"stage": "generation", "capability": capability_id, "note": "all_atom_gradient_design"}],
                    design_seed=design_seed,
                    trace_rel=trace_rel,
                )
                all_candidates.append(cand)
                log_lines.append(
                    f"[{cand_id}] seed={design_seed} steps={designer.optimization_step} "
                    f"opt={opt_sec}s refold={refold_sec}s seq={opt_seq} "
                    f"boltz1_self_iptm={cand['boltz1_self_metrics'].get('boltz1_self_iptm')}"
                )
                log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

                # Optional tied redesign (multistate-aware; positive uint32 seed enforced!)
                if int(args.redesign_seqs) > 0:
                    redesign_seed = effective_uint32_seed(design_seed * 100 + 1, salt=f"redesign:{d}")
                    try:
                        motif_indices = designer.fixed_mask.nonzero(as_tuple=True)[0].tolist()
                    except Exception:
                        motif_indices = None
                    parent_states = [
                        {
                            "state_index": st["state_index"],
                            "structure_path": st["structure_path"],
                            "structure_sha256": st["structure_sha256"],
                        }
                        for st in cand["states"]
                    ]
                    if polymer_type in ("rna", "dna"):
                        redesign_tool = "na_mpnn_tied"
                        redesign_seqs_out, _, _ = perform_tied_nampnn_redesign(
                            design_dir=str(raw_design_dir),
                            state_results=structs,
                            polymer_type=polymer_type,
                            num_seqs=int(args.redesign_seqs),
                            motif_indices=motif_indices,
                            temperature=float(args.redesign_temperature),
                            seed=redesign_seed,
                        )
                        regen_dir = raw_design_dir / "nampnn" / "boltz_regen"
                    else:
                        redesign_tool = "ligandmpnn_tied"
                        redesign_seqs_out, _, _ = _run_seeded_tied_lmpnn(
                            nacraft_pkg_dir,
                            design_dir=raw_design_dir,
                            state_results=structs,
                            num_seqs=int(args.redesign_seqs),
                            motif_indices=motif_indices,
                            temperature=float(args.redesign_temperature),
                            seed=redesign_seed,
                        )
                        regen_dir = raw_design_dir / "lmpnn" / "boltz_regen"

                    # NA-MPNN and LigandMPNN write the native input sequence as FASTA record 0 before
                    # the sampled sequences; strip that leading native echo so redesign_seqs=K produces K designs.
                    if (
                        len(redesign_seqs_out) > int(args.redesign_seqs)
                        and str(redesign_seqs_out[0]).strip().upper() == opt_seq
                    ):
                        redesign_seqs_out = redesign_seqs_out[1:]

                    regen_dir.mkdir(parents=True, exist_ok=True)
                    redesign_seeds_used.append({
                        "parent_candidate_id": cand_id,
                        "tool": redesign_tool,
                        "seed": redesign_seed,
                        "sequences_returned": len(redesign_seqs_out),
                    })
                    for r_idx, r_seq in enumerate(redesign_seqs_out):
                        r_seq_clean = str(r_seq).strip().upper()
                        if not r_seq_clean:
                            continue
                        r_prefix = f"{redesign_tool}_seq{r_idx}_"
                        regen_structs = _run_get_final_structs_observed(
                            designer,
                            samples=int(args.refold_samples),
                            label=f"{cand_id}_{redesign_tool}_{r_idx}",
                            set_seq=r_seq_clean,
                        )
                        mydesign_utils.save_structs(regen_structs, str(regen_dir), prefix=r_prefix)
                        r_lineage = sm.append_lineage_chain(
                            base_lineage,
                            {
                                "capability": f"{capability_id}:{redesign_tool}",
                                "architecture_family": "nampnn" if polymer_type in ("rna", "dna") else "ligandmpnn",
                                "stage_role": "sequence_design",
                            },
                        )
                        r_seed = effective_uint32_seed(redesign_seed + r_idx, salt=f"redesign:{d}:{r_idx}")
                        r_cand = _register_candidate_from_structs(
                            candidate_id=f"{cand_id}_{redesign_tool}_{r_idx}",
                            candidate_source=redesign_tool,
                            seq=r_seq_clean,
                            structs=regen_structs,
                            raw_dir=regen_dir,
                            prefix=r_prefix,
                            lineage_chain=r_lineage,
                            provenance_routes=[
                                {"stage": "generation", "capability": capability_id, "note": "all_atom_gradient_design"},
                                {"stage": "sequence_design", "capability": f"{capability_id}:{redesign_tool}", "note": "tied_sequence_redesign"},
                            ],
                            design_seed=r_seed,
                            parent_state_structures=parent_states,
                        )
                        all_candidates.append(r_cand)
                        log_lines.append(
                            f"[{r_cand['candidate_id']}] redesign_seed={redesign_seed} seq={r_seq_clean} "
                            f"boltz1_self_iptm={r_cand['boltz1_self_metrics'].get('boltz1_self_iptm')}"
                        )
                        log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

                _flush_progress()
        finally:
            os.chdir(orig_cwd)

    if not all_candidates:
        raise RuntimeError("NACraft produced zero candidates")
    return 0
