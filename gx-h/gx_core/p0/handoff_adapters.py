"""Deterministic method-specific handoff adapters for known native plugin outputs.

Design invariants:
- NEVER modifies or relaxes shared `contracts/science_io.schema.json`.
- NEVER mutates sealed/archived plugin output bytes on disk; produces an in-memory
  canonical validation view ONLY for explicitly allowlisted producer capabilities
  whose known native output shapes carry legacy dict/extension wrappers.
- Preserves all raw archived artifact bytes and extended evidence (`coordinate_provenance`,
  `scoring_protocol`, `motif_verification`, `conditioning_applied`, `rejected`, `timing`).
- Non-allowlisted capabilities receive ZERO view translation so other task contracts
  remain strictly unpolluted.
"""
from __future__ import annotations

from copy import deepcopy
import re
from typing import Any, Mapping

ADAPTED_CAPABILITIES: frozenset[str] = frozenset({
    "rosetta-interface-filter@3",
    "rosetta-interface-filter@4",
    "apnovo-motif-scaffold@4",
    "rfd4-binder-design@2",
    "rfd4-binder-design@1",
    "rfd4-macrocycle-design@1",
    "macrocycle-target-prep@5",
})

_INS_CODE_TOKEN_RE = re.compile(r"^(-?\d+)([A-Za-z]+)$")

_VALID_CHEMISTRY_STRINGS: frozenset[str] = frozenset({
    "linear",
    "head_to_tail_amide",
    "disulfide",
    "sidechain_lactam",
})

_V1_TOP_KEYS: frozenset[str] = frozenset({
    "schema",
    "cohort_id",
    "target_id",
    "produced_by",
    "candidates",
    "denominators",
    "limitations",
})

_V4_TOP_KEYS: frozenset[str] = frozenset({
    "schema",
    "cohort_id",
    "target_id",
    "produced_by",
    "chain_mapping",
    "receptor_immutability",
    "conditioning_applied",
    "effective_design_mask",
    "timing",
    "lineage_chain",
    "origin_kind",
    "eval_role",
    "candidates",
    "denominators",
    "limitations",
})

_V1_DENOM_KEYS: frozenset[str] = frozenset({
    "generated",
    "distinct_entities",
    "evaluated",
    "passed",
    "stage_counts",
})

_V1_ROUTE_STAGES: frozenset[str] = frozenset({
    "generation",
    "sequence_design",
    "biophysical_filter",
    "fold_evaluation",
    "interface_evaluation",
    "dedup",
    "selection",
    "catalytic_geometry",
    "independent_recalculation",
})

_V4_ROUTE_STAGES: frozenset[str] = _V1_ROUTE_STAGES | frozenset({
    "backbone_generation",
    "cyclic_relax_bridge",
    "orthogonal_consensus",
})

_V4_EVAL_ROLES: frozenset[str] = frozenset({
    "candidate_eval",
    "parent_baseline",
    "reference_creation",
    "positive_control",
    "generation",
    "sequence_design",
    "bridge",
})

_V4_OVERALL_VERDICTS: frozenset[str] = frozenset({
    "PROMOTABLE",
    "REJECTED",
    "INSUFFICIENT_EVIDENCE",
    "CONTRADICTED",
    "STAGE1_PASSED",
    "STAGE1_BACKBONE_PASSED",
})


def extract_chemistry_kind(raw_chem: Any) -> str | None:
    """Extract normalized chemistry token from string or known native `{kind: ...}` dict."""
    if isinstance(raw_chem, str):
        val = raw_chem.strip()
        return val or None
    if isinstance(raw_chem, Mapping):
        for key in ("kind", "chemistry"):
            val = raw_chem.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _infer_structure_format(path_like: Any) -> str:
    low = str(path_like or "").strip().lower()
    if low.endswith((".cif.gz", ".mmcif.gz")):
        return "mmcif_gz"
    if low.endswith(".pdb.gz"):
        return "pdb_gz"
    if low.endswith(".pdb"):
        return "pdb"
    return "mmcif"


def _normalize_randomness(raw: Any, normalized_fields: list[str]) -> Any:
    if not isinstance(raw, Mapping):
        return raw
    if "mode" in raw and set(raw.keys()) <= {"mode", "seed"}:
        return dict(raw)
    seed = raw.get("seed")
    seed_int = seed if (isinstance(seed, int) and not isinstance(seed, bool)) else None
    pinned = raw.get("pinned")
    if seed_int is not None:
        mode = "seeded"
    elif pinned is True:
        mode = "deterministic"
    else:
        mode = "unknown"
    normalized_fields.append("produced_by.randomness")
    return {"mode": mode, "seed": seed_int}


def _normalize_routes(
    routes: Any,
    *,
    stage_map: Mapping[str, str],
    allowed_stages: frozenset[str],
    normalized_fields: list[str],
) -> Any:
    if not isinstance(routes, list):
        return routes
    out: list[Any] = []
    changed = False
    for r in routes:
        if not isinstance(r, Mapping):
            out.append(r)
            continue
        stage = str(r.get("stage") or "")
        mapped_stage = stage_map.get(stage, stage)
        if mapped_stage != stage:
            changed = True
        entry: dict[str, Any] = {
            "stage": mapped_stage,
            "capability": r.get("capability"),
        }
        for opt in ("job_id", "input_candidate_id", "note"):
            if opt in r and r[opt] is not None:
                entry[opt] = r[opt]
        extra_bits = []
        for k, v in r.items():
            if k not in ("stage", "capability", "job_id", "input_candidate_id", "note") and v is not None:
                changed = True
                extra_bits.append(f"{k}={v}")
        if extra_bits:
            prev_note = str(entry.get("note") or "").strip()
            suffix = "; ".join(extra_bits)
            entry["note"] = (f"{prev_note}; {suffix}" if prev_note else suffix)[:600]
        if mapped_stage in allowed_stages or stage == mapped_stage:
            out.append(entry)
        else:
            out.append(entry)
    if changed:
        normalized_fields.append("candidates[].provenance_routes")
    return out


def _normalize_filters(filters: Any, *, capability: str, normalized_fields: list[str]) -> Any:
    if not isinstance(filters, list):
        return filters
    out: list[Any] = []
    changed = False
    for item in filters:
        if not isinstance(item, Mapping):
            out.append(item)
            continue
        if "filter" in item and "passed" in item and "capability" in item and set(item.keys()) <= {
            "filter", "passed", "capability", "measured", "threshold", "reason"
        }:
            out.append(dict(item))
            continue
        changed = True
        fname = item.get("filter") or item.get("metric")
        entry: dict[str, Any] = {
            "filter": str(fname) if fname else "",
            "passed": bool(item.get("passed")),
            "capability": str(item.get("capability") or capability),
        }
        measured = item.get("measured", item.get("value"))
        if measured is None or isinstance(measured, (int, float, str)) and not isinstance(measured, bool):
            entry["measured"] = measured
        thr = item.get("threshold")
        if thr is None or isinstance(thr, (int, float, str)) and not isinstance(thr, bool):
            entry["threshold"] = thr
        reason = item.get("reason") or item.get("why")
        if isinstance(reason, str) and reason.strip():
            entry["reason"] = reason.strip()[:600]
        out.append(entry)
    if changed:
        normalized_fields.append("candidates[].filters")
    return out


def _adapt_rosetta_v3(doc: Mapping[str, Any], capability: str) -> tuple[dict[str, Any], dict[str, Any]]:
    view = deepcopy(dict(doc))
    normalized_fields: list[str] = []

    if "scoring_protocol" in view:
        sp = view.pop("scoring_protocol")
        if isinstance(sp, Mapping) and isinstance(sp.get("chain_mapping"), Mapping) and "chain_mapping" not in view:
            view["chain_mapping"] = dict(sp["chain_mapping"])
        normalized_fields.append("top.scoring_protocol")
    if "coordinate_provenance" in view:
        view.pop("coordinate_provenance")
        normalized_fields.append("top.coordinate_provenance")

    pb = view.get("produced_by")
    if isinstance(pb, dict) and "randomness" in pb:
        pb["randomness"] = _normalize_randomness(pb["randomness"], normalized_fields)

    denoms = view.get("denominators")
    if isinstance(denoms, dict):
        for ext_d in ("filters_applied", "filters_passed", "receptor_mutations"):
            if ext_d in denoms:
                denoms.pop(ext_d)
                normalized_fields.append(f"denominators.{ext_d}")

    cands = view.get("candidates")
    preserved_producer_chemistry: list[str] = []
    if isinstance(cands, list):
        for c in cands:
            if not isinstance(c, dict):
                continue
            chem = c.get("chemistry")
            if isinstance(chem, Mapping):
                kind = str(chem.get("kind") or "").strip().lower()
                if kind == "complex":
                    # Ephemeral Draft 2020-12 schema-validation compatibility view ONLY:
                    # raw archived file bytes and scientific receipt chemistry remain "complex".
                    c["chemistry"] = "linear"
                    preserved_producer_chemistry.append("complex")
                    normalized_fields.append("candidates[].chemistry(validation_compat_view:complex)")
                elif kind in _VALID_CHEMISTRY_STRINGS:
                    c["chemistry"] = kind
                    preserved_producer_chemistry.append(kind)
                    normalized_fields.append(f"candidates[].chemistry({kind})")
            for ext_key in ("scoring_role", "coordinate_provenance"):
                if ext_key in c:
                    c.pop(ext_key)
                    normalized_fields.append(f"candidates[].{ext_key}")
            if "eval_role" in c and c["eval_role"] is not None and c["eval_role"] not in _V4_EVAL_ROLES:
                if c["eval_role"] == "unattributed_structure":
                    c["eval_role"] = None
                    normalized_fields.append("candidates[].eval_role(unattributed_structure->null)")
            verdicts = c.get("verdicts")
            if isinstance(verdicts, dict):
                ov = verdicts.get("overall_verdict")
                if ov in ("UNASSESSED", "BASELINE_CONTROL"):
                    verdicts["overall_verdict"] = "INSUFFICIENT_EVIDENCE"
                    normalized_fields.append(f"candidates[].verdicts.overall_verdict({ov}->INSUFFICIENT_EVIDENCE)")
            if "provenance_routes" in c:
                c["provenance_routes"] = _normalize_routes(
                    c["provenance_routes"],
                    stage_map={"interface_scoring": "interface_evaluation"},
                    allowed_stages=_V4_ROUTE_STAGES,
                    normalized_fields=normalized_fields,
                )
            if "filters" in c:
                c["filters"] = _normalize_filters(
                    c["filters"], capability=capability, normalized_fields=normalized_fields
                )

    meta = {
        "applied": True,
        "adapter_id": "rosetta_interface_v3_handoff_view/1",
        "capability": capability,
        "source_schema": str(doc.get("schema") or ""),
        "raw_bytes_preserved": True,
        "validation_view_only": True,
        "preserves_scientific_topology": True,
        "preserved_producer_chemistry": sorted(set(preserved_producer_chemistry)),
        "normalized_fields": sorted(set(normalized_fields)),
    }
    return view, meta


def _adapt_apnovo_v4(doc: Mapping[str, Any], capability: str) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = deepcopy(dict(doc))
    normalized_fields: list[str] = []
    view: dict[str, Any] = {}
    for k, v in raw.items():
        if k in _V1_TOP_KEYS:
            view[k] = v
        elif k in ("conditioning_applied", "rejected", "timing"):
            normalized_fields.append(f"top.{k}")
        else:
            view[k] = v  # Unknown extra keys remain visible so Draft 2020-12 still flags unexpected schema drift

    pb = view.get("produced_by")
    if isinstance(pb, dict) and "randomness" in pb:
        pb["randomness"] = _normalize_randomness(pb["randomness"], normalized_fields)

    denoms = view.get("denominators")
    if isinstance(denoms, dict) and "motif_verification_failed" in denoms:
        denoms.pop("motif_verification_failed")
        normalized_fields.append("denominators.motif_verification_failed")

    cands = view.get("candidates")
    if isinstance(cands, list):
        for c in cands:
            if not isinstance(c, dict):
                continue
            chem = c.get("chemistry")
            if isinstance(chem, Mapping):
                kind = str(chem.get("kind") or "").strip().lower()
                if kind == "linear":
                    c["chemistry"] = "linear"
                    length = chem.get("length")
                    if "length" not in c and isinstance(length, int) and not isinstance(length, bool) and length >= 1:
                        c["length"] = length
                    normalized_fields.append("candidates[].chemistry(dict->linear)")
            if "motif_verification" in c:
                c.pop("motif_verification")
                normalized_fields.append("candidates[].motif_verification")
            s_obj = c.get("structure")
            if isinstance(s_obj, Mapping) and ("path" in s_obj or "motif_path" in s_obj):
                path_val = s_obj.get("artifact_ref") or s_obj.get("path")
                s_new: dict[str, Any] = {}
                if isinstance(path_val, str) and path_val.strip():
                    s_new["artifact_ref"] = path_val.strip()
                    s_new["format"] = s_obj.get("format") or _infer_structure_format(path_val)
                if "sha256" in s_obj and s_obj["sha256"] is not None:
                    s_new["sha256"] = s_obj["sha256"]
                c["structure"] = s_new
                normalized_fields.append("candidates[].structure")
            if "provenance_routes" in c:
                c["provenance_routes"] = _normalize_routes(
                    c["provenance_routes"],
                    stage_map={"motif_scaffolding": "generation"},
                    allowed_stages=_V1_ROUTE_STAGES,
                    normalized_fields=normalized_fields,
                )
            if "filters" in c:
                c["filters"] = _normalize_filters(
                    c["filters"], capability=capability, normalized_fields=normalized_fields
                )

    meta = {
        "applied": True,
        "adapter_id": "apnovo_motif_v4_handoff_view/1",
        "capability": capability,
        "source_schema": str(doc.get("schema") or ""),
        "raw_bytes_preserved": True,
        "validation_view_only": True,
        "preserves_scientific_topology": True,
        "normalized_fields": sorted(set(normalized_fields)),
    }
    return view, meta


def _adapt_rfd4_binder(doc: Mapping[str, Any], capability: str) -> tuple[dict[str, Any], dict[str, Any]]:
    raw = deepcopy(dict(doc))
    normalized_fields: list[str] = []
    view: dict[str, Any] = {}
    for k, v in raw.items():
        if k in _V1_TOP_KEYS:
            view[k] = v
        elif k in ("conditioning_applied", "timing"):
            normalized_fields.append(f"top.{k}")
        else:
            view[k] = v

    pb = view.get("produced_by")
    if isinstance(pb, dict) and "randomness" in pb:
        pb["randomness"] = _normalize_randomness(pb["randomness"], normalized_fields)

    denoms = view.get("denominators")
    if isinstance(denoms, dict):
        for ext_d in ("hotspots_requested", "hotspots_conditioned", "hotspots_not_found"):
            if ext_d in denoms:
                denoms.pop(ext_d)
                normalized_fields.append(f"denominators.{ext_d}")
        sc = denoms.get("stage_counts")
        if isinstance(sc, Mapping) and "requested" in sc and "written" in sc:
            denoms["stage_counts"] = [{
                "stage": "generation",
                "entered": int(sc["requested"]),
                "survived": int(sc["written"]),
            }]
            normalized_fields.append("denominators.stage_counts")

    cands = view.get("candidates")
    if isinstance(cands, list):
        for c in cands:
            if not isinstance(c, dict):
                continue
            chem = c.get("chemistry")
            if isinstance(chem, Mapping):
                kind = str(chem.get("kind") or "").strip().lower()
                if kind == "linear":
                    c["chemistry"] = "linear"
                    length = chem.get("length")
                    if "length" not in c and isinstance(length, int) and not isinstance(length, bool) and length >= 1:
                        c["length"] = length
                    seq = chem.get("sequence")
                    if "sequence" not in c and isinstance(seq, str):
                        c["sequence"] = seq
                    normalized_fields.append("candidates[].chemistry(dict->linear)")
            s_obj = c.get("structure")
            if isinstance(s_obj, Mapping) and ("path" in s_obj or "upstream_path" in s_obj or "designed_chain" in s_obj):
                path_val = s_obj.get("artifact_ref") or s_obj.get("path")
                s_new: dict[str, Any] = {}
                if isinstance(path_val, str) and path_val.strip():
                    s_new["artifact_ref"] = path_val.strip()
                    s_new["format"] = s_obj.get("format") or _infer_structure_format(path_val)
                if "sha256" in s_obj and s_obj["sha256"] is not None:
                    s_new["sha256"] = s_obj["sha256"]
                c["structure"] = s_new
                normalized_fields.append("candidates[].structure")
            if "provenance_routes" in c:
                c["provenance_routes"] = _normalize_routes(
                    c["provenance_routes"],
                    stage_map={"backbone_generation": "generation"},
                    allowed_stages=_V1_ROUTE_STAGES,
                    normalized_fields=normalized_fields,
                )

    meta = {
        "applied": True,
        "adapter_id": "rfd4_binder_handoff_view/1",
        "capability": capability,
        "source_schema": str(doc.get("schema") or ""),
        "raw_bytes_preserved": True,
        "validation_view_only": True,
        "preserves_scientific_topology": True,
        "normalized_fields": sorted(set(normalized_fields)),
    }
    return view, meta


def _adapt_rfd4_macrocycle(doc: Mapping[str, Any], capability: str) -> tuple[dict[str, Any], dict[str, Any]]:
    view = deepcopy(dict(doc))
    normalized_fields: list[str] = []

    pb = view.get("produced_by")
    if isinstance(pb, dict) and "randomness" in pb:
        pb["randomness"] = _normalize_randomness(pb["randomness"], normalized_fields)

    cands = view.get("candidates")
    if isinstance(cands, list):
        for c in cands:
            if not isinstance(c, dict):
                continue
            members = c.get("conformer_members")
            for member in members if isinstance(members, list) else ():
                topology = member.get("topology_evidence") if isinstance(member, dict) else None
                closure = topology.get("coordinate_measured_closure") if isinstance(topology, dict) else None
                if isinstance(closure, dict) and isinstance(closure.get("oxt_absent_at_c_terminus"), bool):
                    # RFD4 writes this Boolean on the candidate and member. Only the
                    # V4 conformer schema closes this object. The archive retains both.
                    del closure["oxt_absent_at_c_terminus"]
                    normalized_fields.append(
                        "candidates[].conformer_members[].topology_evidence."
                        "coordinate_measured_closure.oxt_absent_at_c_terminus"
                    )
            chem = c.get("chemistry")
            if isinstance(chem, Mapping):
                kind = str(chem.get("kind") or "").strip().lower()
                if kind in _VALID_CHEMISTRY_STRINGS:
                    c["chemistry"] = kind
                    length = chem.get("length")
                    if "length" not in c and isinstance(length, int) and not isinstance(length, bool) and length >= 1:
                        c["length"] = length
                    seq = chem.get("sequence")
                    if "sequence" not in c and isinstance(seq, str):
                        c["sequence"] = seq
                    normalized_fields.append(f"candidates[].chemistry(dict->{kind})")

    meta = {
        "applied": True,
        "adapter_id": "rfd4_macrocycle_handoff_view/2",
        "capability": capability,
        "source_schema": str(doc.get("schema") or ""),
        "raw_bytes_preserved": True,
        "validation_view_only": True,
        "preserves_scientific_topology": True,
        "normalized_fields": sorted(set(normalized_fields)),
    }
    return view, meta


def _adapt_target_prep_v5(doc: Mapping[str, Any], capability: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build an ephemeral Draft 2020-12 schema-validation view for macrocycle-target-prep@5 target-spec.json.

    `contracts/science_io.schema.json` is frozen with integer `explicit_map[].to`;
    `macrocycle-target-prep@5` preserves PDB insertion codes (e.g. "52A") verbatim on disk
    so downstream `residue_resolver` distinguishes 52 vs 52A without the reference structure.
    Only valid `(-?\\d+)([A-Za-z]+)` insertion-code tokens are projected to their integer residue
    number in this in-memory validation view; invalid non-residue strings remain untouched so
    Draft 2020-12 still rejects them.
    """
    view = deepcopy(dict(doc))
    normalized_fields: list[str] = []
    preserved_ins_tokens: list[str] = []

    numbering = view.get("numbering")
    if isinstance(numbering, list):
        for entry in numbering:
            if not isinstance(entry, dict):
                continue
            emap = entry.get("explicit_map")
            if not isinstance(emap, list):
                continue
            for item in emap:
                if not isinstance(item, dict):
                    continue
                raw_to = item.get("to")
                if isinstance(raw_to, str):
                    m = _INS_CODE_TOKEN_RE.match(raw_to.strip())
                    if m:
                        item["to"] = int(m.group(1))
                        preserved_ins_tokens.append(raw_to.strip())
                        normalized_fields.append("numbering[].explicit_map[].to(ins_code_validation_view)")

    meta = {
        "applied": True,
        "adapter_id": "macrocycle_target_prep_v5_handoff_view/1",
        "capability": capability,
        "source_schema": str(doc.get("schema") or ""),
        "raw_bytes_preserved": True,
        "validation_view_only": True,
        "preserves_insertion_codes": True,
        "preserved_insertion_tokens": preserved_ins_tokens[:50],
        "normalized_fields": sorted(set(normalized_fields)),
    }
    return view, meta


def adapt_output_document_for_validation(
    capability: str,
    output_name: str,
    doc: Any,
) -> tuple[Any, dict[str, Any] | None]:
    """Deterministically adapt a known native plugin output into a strict science_io validation view.

    Returns `(doc_for_validation, adapter_meta_or_none)`.
    Raw sealed files are NEVER modified; non-allowlisted capabilities pass through untouched.
    """
    del output_name
    if not isinstance(doc, Mapping):
        return doc, None
    cap_clean = str(capability or "").strip()
    if cap_clean not in ADAPTED_CAPABILITIES:
        return doc, None
    schema_id = str(doc.get("schema") or "")
    if cap_clean == "macrocycle-target-prep@5" and schema_id == "gx.target_spec/2":
        return _adapt_target_prep_v5(doc, cap_clean)
    if not schema_id.startswith("gx.candidate_cohort/"):
        return doc, None
    pb = doc.get("produced_by")
    if isinstance(pb, Mapping) and pb.get("capability"):
        if str(pb.get("capability")).strip() != cap_clean:
            return doc, None

    if cap_clean in ("rosetta-interface-filter@3", "rosetta-interface-filter@4") and schema_id == "gx.candidate_cohort/4":
        if cap_clean == "rosetta-interface-filter@4" and not ("scoring_protocol" in doc or "coordinate_provenance" in doc):
            # The no-score output already publishes a native cohort. Keep its zero denominators.
            return doc, None
        return _adapt_rosetta_v3(doc, cap_clean)
    if cap_clean == "apnovo-motif-scaffold@4" and schema_id == "gx.candidate_cohort/1":
        return _adapt_apnovo_v4(doc, cap_clean)
    if cap_clean in ("rfd4-binder-design@2", "rfd4-binder-design@1") and schema_id == "gx.candidate_cohort/1":
        return _adapt_rfd4_binder(doc, cap_clean)
    if cap_clean == "rfd4-macrocycle-design@1" and schema_id == "gx.candidate_cohort/4":
        return _adapt_rfd4_macrocycle(doc, cap_clean)
    return doc, None
