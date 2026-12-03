"""Three-layer scientific verification receipts & Draft 2020-12 Schema validation.

Runs STRICTLY OUTSIDE SQLite write transactions (`assert not conn.in_transaction`):
  Layer 1 — Frozen Intent: `TargetSpec` / `parent_cohort` / `evaluation_criteria` / `input_structure` SHAs
  Layer 2 — Model Actual-Read Receipts: Boltz@5 preflight (`boltz-parse-verification.json`),
            AF3 actual `modelSeeds`/templates & unique `(seed, sample)` conformer deduplication,
            MSA actual read counts (`n_msa` / `msa_depth`).
  Layer 3 — Independent Coordinate Recomputation (`gx_struct_math`):
            - Tetrahedral signed chiral volume V vs reference/declared chirality (`6BEN` F1)
            - Specified-endpoint closure distance, `_struct_conn`, residual `OXT`
            - Source-aware atom masking (`occupancy <= 0` preserved, `(0,0,0)` origin sidechains stripped,
              `valid_backbone_fraction` & `valid_sidechain_atom_fraction`) (`6EQE` F3/F4)
            - Decoupled intra-ring clashes, cross-interface severe clashes `< 2.0 A`,
              clash-filtered hotspots (`< 2.0 A` excluded from `< 4.0 A`) (`7ZKR` F5)
            - Full locked-receptor sequence conservation against `TargetSpec` (`1QYS` F2)
  Schema — Draft 2020-12 JSON Schema validation against `contracts/science_io.schema.json`.
  Eligibility — Per-(member_id, structure_sha256, downstream_purpose) consumption eligibility records
                bound strictly to the final staged/published byte SHA-256s.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Mapping, Sequence

import gx_struct_math as sm

from .. import config
from ..artifacts import ArtifactService
from ..domain import ids
from . import consumption_gate, handoff_adapters

RECEIPT_SCHEMA = "gx.sci_verification_receipt/1"

# Observable telemetry counters for offline fast-path & benchmark audits
_SETTLE_VERIFICATION_STATS: dict[str, int] = {
    "fast_path_skips": 0,
    "verified_jobs": 0,
    "coordinate_files_scanned": 0,
    "schema_docs_checked": 0,
}


def get_settle_verification_stats() -> dict[str, int]:
    return dict(_SETTLE_VERIFICATION_STATS)


def reset_settle_verification_stats() -> None:
    for k in _SETTLE_VERIFICATION_STATS:
        _SETTLE_VERIFICATION_STATS[k] = 0


_NON_STRUCTURAL_ARCHIVE_CAPABILITIES: frozenset[str] = frozenset({
    "arxiv-search", "arxiv-fetch", "pubmed-search", "pubmed-fetch",
    "europepmc-search", "europepmc-fetch", "literature-search", "literature-fetch",
    "literature-archive", "social-workflow-search", "yeast-enzyme-evidence",
    "yeast-enzyme-lookup", "yeast-enzyme-index", "yeast-enzyme-mcp",
    "yeast-enzyme-uniprot", "text-archive", "document-archive",
})

_NON_STRUCTURAL_ARTIFACT_KINDS: frozenset[str] = frozenset({
    "literature_record", "literature_attachment", "paper_attachment",
    "article_attachment", "document_archive", "text_archive", "citation_bundle",
    "search_results", "web_extract", "markdown_report", "plain_text",
})

_GOVERNED_SCIENTIFIC_KINDS: frozenset[str] = frozenset({
    "gx_candidate_cohort", "candidate_cohort", "gx_target_spec",
    "gx_evaluation_criteria", "mmcif_structure", "pdb_structure",
    "predicted_structure", "refolded_complex", "designed_structure",
    "consensus_verdict", "interface_metrics", "stage1_qc",
})


def should_run_scientific_verification(
    capability: str,
    admission: Mapping[str, Any] | None,
    raw_outputs: Sequence[Mapping[str, Any]] | None,
    documents_out: Mapping[str, tuple[str, Any]] | None,
) -> bool:
    """Contract-driven fast-path classifier executed BEFORE reading any staged coordinate or schema.

    - Literature, text, citation, search, or attachment archive jobs settle on the fast path
      with 0 coordinate reads, 0 structure schema scans, and 0 model calls — even if an article
      carries an attached .pdb/.cif file or its path/text mentions a target or plugin name.
    - Governed structural / sequence-design / evaluation jobs run full 3-layer verification.
    """
    cap_base = str(capability or "").strip().split("@")[0].lower()
    if cap_base in _NON_STRUCTURAL_ARCHIVE_CAPABILITIES:
        _SETTLE_VERIFICATION_STATS["fast_path_skips"] += 1
        return False

    # Check declared output port roles / artifact kinds from producer contract
    out_kinds: set[str] = set()
    has_non_archive_struct = False
    for item in raw_outputs or ():
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("artifact_kind") or item.get("kind") or "").strip().lower()
        role = str(item.get("output_role") or item.get("role") or "").strip().lower()
        if kind:
            out_kinds.add(kind)
        if kind in _NON_STRUCTURAL_ARTIFACT_KINDS or role in ("literature_attachment", "text_archive", "attachment"):
            continue
        if kind in _GOVERNED_SCIENTIFIC_KINDS:
            has_non_archive_struct = True
        name = str(item.get("name") or "").lower()
        if name.endswith(("boltz-parse-verification.json", "candidate-cohort.json", "consensus-verdict.json", "stage1-qc.json")):
            has_non_archive_struct = True
        if name.endswith((".cif", ".mmcif", ".pdb")) and kind not in _NON_STRUCTURAL_ARTIFACT_KINDS:
            has_non_archive_struct = True

    for doc_name, entry in (documents_out or {}).items():
        kind = str(entry[0] if isinstance(entry, tuple) and entry else "").strip().lower()
        doc = entry[1] if isinstance(entry, tuple) and len(entry) > 1 else None
        if kind:
            out_kinds.add(kind)
        if kind in _NON_STRUCTURAL_ARTIFACT_KINDS:
            continue
        if kind in _GOVERNED_SCIENTIFIC_KINDS:
            has_non_archive_struct = True
        if isinstance(doc, Mapping):
            sch = str(doc.get("schema") or "")
            if sch.startswith(("gx.candidate_cohort/", "gx.target_spec/", "gx.evaluation_criteria/", "gx.boltz_parse_verification/")):
                has_non_archive_struct = True
        if str(doc_name).lower().endswith(("boltz-parse-verification", "candidate-cohort", "consensus-verdict", "stage1-qc")):
            has_non_archive_struct = True

    if has_non_archive_struct:
        return True

    # If admission inputs explicitly declare a governed target_spec / evaluation_criteria and
    # outputs are not pure non-structural archive kinds, verify.
    if out_kinds and out_kinds <= _NON_STRUCTURAL_ARTIFACT_KINDS:
        _SETTLE_VERIFICATION_STATS["fast_path_skips"] += 1
        return False
    adm_inputs = (admission or {}).get("inputs") if isinstance(admission, Mapping) else ()
    if any(
        isinstance(inp, Mapping) and str(inp.get("role") or "").lower() in ("target_spec", "evaluation_criteria", "parent_cohort")
        for inp in (adm_inputs or ())
    ) and not (out_kinds and out_kinds <= _NON_STRUCTURAL_ARTIFACT_KINDS):
        return True

    _SETTLE_VERIFICATION_STATS["fast_path_skips"] += 1
    return False


@lru_cache(maxsize=2)
def _load_science_io_schema() -> dict[str, Any]:
    path = config.HARNESS_ROOT / "contracts" / "science_io.schema.json"
    return json.loads(path.read_text(encoding="utf-8"))


@lru_cache(maxsize=2)
def _draft202012_validator():
    try:
        import jsonschema  # type: ignore[import-untyped]
    except ImportError:
        return None
    schema = _load_science_io_schema()
    return jsonschema.Draft202012Validator(schema)


def validate_science_io_document(doc: Any) -> dict[str, Any]:
    """Validate a GX science I/O JSON document against `contracts/science_io.schema.json`
    using Draft 2020-12 JSON Schema validation.
    """
    if not isinstance(doc, Mapping):
        return {"checked": True, "validator": "draft_2020_12", "valid": False, "errors": ["Document is not a JSON object"]}
    schema_id = str(doc.get("schema") or "")
    if not schema_id.startswith((
        "gx.candidate_cohort/",
        "gx.target_spec/",
        "gx.evaluation_criteria/",
        "gx.molecule_adjudication/",
        "gx.sci_verification_receipt/",
    )):
        return {"checked": False, "validator": "skipped_non_science_io", "valid": True, "errors": []}

    validator = _draft202012_validator()
    if validator is not None:
        errors = []
        for err in validator.iter_errors(dict(doc)):
            path_str = ".".join(str(p) for p in err.path) or "$"
            errors.append(f"{path_str}: {err.message[:240]}")
        return {
            "checked": True,
            "validator": "jsonschema.Draft202012Validator",
            "schema_id": schema_id,
            "valid": len(errors) == 0,
            "errors": errors[:25],
        }

    # Minimal stdlib structural check when running inside an interpreter without jsonschema installed
    errors = []
    if schema_id.startswith("gx.candidate_cohort/"):
        for req in ("schema", "cohort_id", "target_id", "candidates"):
            if req not in doc:
                errors.append(f"$: missing required property {req!r}")
        if not isinstance(doc.get("candidates"), list):
            errors.append("$.candidates: must be a list")
    elif schema_id.startswith("gx.target_spec/"):
        for req in ("schema", "target_id", "entities"):
            if req not in doc:
                errors.append(f"$: missing required property {req!r}")
    elif schema_id.startswith("gx.evaluation_criteria/"):
        for req in ("schema", "criteria_version", "target_spec_sha256", "dimensions"):
            if req not in doc:
                errors.append(f"$: missing required property {req!r}")
    return {
        "checked": True,
        "validator": "stdlib_fallback",
        "schema_id": schema_id,
        "valid": len(errors) == 0,
        "errors": errors[:25],
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_load_json_file(path: Path) -> dict[str, Any] | None:
    try:
        obj = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _extract_target_intent(target_spec: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(target_spec, Mapping):
        return {
            "target_id": None,
            "locked_receptors": {},
            "binder_chains": [],
            "hotspots": [],
            "chemistry": None,
            "cyclic_requested": False,
            "declared_chiralities": None,
            "endpoint_a": None,
            "endpoint_b": None,
            "fixed_receptor_required": False,
        }
    locked_receptors: dict[str, str] = {}
    binder_chains: list[str] = []
    for ent in target_spec.get("entities") or ():
        if not isinstance(ent, Mapping):
            continue
        role = str(ent.get("role") or "").lower()
        ch = str(ent.get("chain") or "").strip()
        seq = str(ent.get("sequence") or "").strip()
        if role in ("target", "receptor") and ch and seq:
            locked_receptors[ch] = seq
        elif role in ("binder", "design", "designed", "ligand", "ligand_protein") and ch:
            binder_chains.append(ch)
    hotspots = list(target_spec.get("hotspot_residues") or target_spec.get("hotspots") or ())
    dc = target_spec.get("design_constraints") if isinstance(target_spec.get("design_constraints"), Mapping) else {}
    endpoint_a = None
    endpoint_b = None
    if isinstance(dc, Mapping):
        ce = dc.get("closure_endpoints") if isinstance(dc.get("closure_endpoints"), Mapping) else {}
        endpoint_a = dc.get("endpoint_a") or ce.get("endpoint_a") or ce.get("a")
        endpoint_b = dc.get("endpoint_b") or ce.get("endpoint_b") or ce.get("b")
    raw_chem = dc.get("chemistry") if isinstance(dc, Mapping) else None
    chem_kind = handoff_adapters.extract_chemistry_kind(raw_chem)
    cyclic_req = bool(isinstance(dc, Mapping) and dc.get("cyclic") is True)
    return {
        "target_id": target_spec.get("target_id"),
        "locked_receptors": locked_receptors,
        "binder_chains": binder_chains,
        "hotspots": hotspots,
        "chemistry": chem_kind,
        "cyclic_requested": cyclic_req,
        "declared_chiralities": dc.get("declared_chiralities") if isinstance(dc, Mapping) else None,
        "endpoint_a": endpoint_a,
        "endpoint_b": endpoint_b,
        "fixed_receptor_required": bool(locked_receptors),
    }


def _extract_criteria_intent(criteria: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(criteria, Mapping):
        return {
            "bond_range_angstrom": None,
            "clash_cutoff_angstrom": 2.0,
            "contact_cutoff_angstrom": 4.0,
            "min_hotspot_hits": None,
            "max_pose_rmsd_angstrom": None,
            "max_inter_model_rmsd_angstrom": None,
            "chemistry": None,
            "closure_required": None,
        }
    dims = criteria.get("dimensions") if isinstance(criteria.get("dimensions"), Mapping) else {}
    geom = dims.get("geometry") if isinstance(dims.get("geometry"), Mapping) else {}
    site = dims.get("site_contact") if isinstance(dims.get("site_contact"), Mapping) else {}
    pose = dims.get("pose_preservation") if isinstance(dims.get("pose_preservation"), Mapping) else {}
    cons = dims.get("inter_model_consensus") if isinstance(dims.get("inter_model_consensus"), Mapping) else {}
    br = geom.get("bond_range_angstrom")
    bond_range = (float(br[0]), float(br[1])) if isinstance(br, (list, tuple)) and len(br) == 2 else None
    closure_req = geom.get("closure_required")
    return {
        "bond_range_angstrom": bond_range,
        "clash_cutoff_angstrom": float(geom.get("min_clash_angstrom") or 2.0),
        "contact_cutoff_angstrom": float(site.get("contact_cutoff_angstrom") or 4.0),
        "min_hotspot_hits": int(site["min_hotspot_hits"]) if site.get("min_hotspot_hits") is not None else None,
        "max_pose_rmsd_angstrom": float(pose["max_pose_rmsd_angstrom"]) if pose.get("max_pose_rmsd_angstrom") is not None else None,
        "max_inter_model_rmsd_angstrom": (
            float(cons["max_inter_model_rmsd_angstrom"])
            if cons.get("max_inter_model_rmsd_angstrom") is not None
            else None
        ),
        "chemistry": handoff_adapters.extract_chemistry_kind(geom.get("chemistry")),
        "closure_required": bool(closure_req) if isinstance(closure_req, bool) else None,
    }


_CYCLIC_CAPABILITY_BASES: frozenset[str] = frozenset({
    "rfd4-macrocycle-design",
    "rfpeptides-macrocycle-design",
    "macrocycle-boltzgen-generate",
    "colabdesign-macrocycle-design",
    "rosetta-macrocycle-bridge",
    "macrocycle-stage1-filter",
    "macrocycle-closure-check",
    "af2-macrocycle-cofold-eval",
    "af3-macrocycle-cofold-eval",
    "macrocycle-boltz2-cofold-eval",
    "protenix-macrocycle-cofold-eval",
    "protenix-20250630-macrocycle-cofold-eval",
    "eval-macrocycle-topology-chem",
    "eval-macrocycle-af2-cyclic-refold",
    "eval-macrocycle-orthogonal-consensus",
    "eval-macrocycle-interface-developability",
    "deposited-macrocycle-qc",
})

_NON_CYCLIC_CHEMISTRIES: frozenset[str] = frozenset({
    "linear", "complex", "protein", "globular", "monomer", "heterodimer", "multimer",
    "protein_complex", "acyclic", "none",
})

_BENIGN_COMP_ALIASES: dict[str, str] = {
    "HID": "HIS", "HIE": "HIS", "HIP": "HIS",
    "CYX": "CYS", "CYM": "CYS",
    "MSE": "MET",
}


def _norm_comp_id(comp: Any) -> str:
    tok = str(comp or "").strip().upper()
    return _BENIGN_COMP_ALIASES.get(tok, tok)


def _is_hex_sha256(val: Any) -> bool:
    if not isinstance(val, str) or len(val) != 64:
        return False
    return all(ch in "0123456789abcdefABCDEF" for ch in val)


def _candidate_declared_shas(cd: Mapping[str, Any]) -> tuple[str | None, set[str]]:
    """Return `(primary_declared_sha, all_declared_shas)` for a cohort candidate."""
    s_obj = cd.get("structure") if isinstance(cd.get("structure"), Mapping) else {}
    el = cd.get("evaluation_lineage") if isinstance(cd.get("evaluation_lineage"), Mapping) else {}
    ordered: list[str] = []
    for raw in (
        s_obj.get("sha256"),
        cd.get("structure_sha256"),
        s_obj.get("post_relax_structure_sha256"),
        el.get("annotated_structure_sha256"),
        el.get("raw_structure_sha256"),
        el.get("conformer_structure_sha256"),
        el.get("post_relax_structure_sha256"),
    ):
        if _is_hex_sha256(raw):
            low = str(raw).lower()
            if low not in ordered:
                ordered.append(low)
    for cm in cd.get("conformer_members") or ():
        if isinstance(cm, Mapping):
            for raw in (
                cm.get("conformer_structure_sha256"),
                (cm.get("structure") or {}).get("sha256") if isinstance(cm.get("structure"), Mapping) else None,
            ):
                if _is_hex_sha256(raw):
                    low = str(raw).lower()
                    if low not in ordered:
                        ordered.append(low)
    primary = ordered[0] if ordered else None
    return primary, set(ordered)


def _resolve_closure_requirement(
    capability: str,
    target_intent: Mapping[str, Any],
    criteria_intent: Mapping[str, Any],
    matched_cand: Mapping[str, Any] | None,
    boltz_preflight: Mapping[str, Any] | None,
) -> tuple[str, bool]:
    """Resolve `(chemistry_label, cyclic_closure_required)` without falsely defaulting linear proteins to cyclic.

    Only enforces cyclic closure when explicitly required by evaluation criteria, TargetSpec,
    candidate declaration, Boltz cyclic parse graph, or an explicitly cyclic/macrocycle method contract.
    """
    cand_chem = None
    cand_topo_cyclic = None
    if isinstance(matched_cand, Mapping):
        cand_chem = handoff_adapters.extract_chemistry_kind(matched_cand.get("chemistry"))
        topo = matched_cand.get("topology_evidence")
        if isinstance(topo, Mapping):
            icr = topo.get("input_closure_requirement")
            if isinstance(icr, Mapping):
                if isinstance(icr.get("cyclic_requested"), bool):
                    cand_topo_cyclic = icr["cyclic_requested"]
                if not cand_chem:
                    cand_chem = handoff_adapters.extract_chemistry_kind(icr.get("chemistry"))

    crit_chem = criteria_intent.get("chemistry")
    crit_closure_req = criteria_intent.get("closure_required")
    targ_chem = target_intent.get("chemistry")
    targ_cyclic = bool(target_intent.get("cyclic_requested"))

    # 1. Explicit evaluation_criteria closure_required boolean takes priority when set
    if crit_closure_req is True:
        chem = next(
            (c for c in (crit_chem, cand_chem, targ_chem) if c and c.lower() not in _NON_CYCLIC_CHEMISTRIES),
            "head_to_tail_amide",
        )
        return str(chem), True
    if crit_closure_req is False:
        preserved = next((c.strip() for c in (cand_chem, crit_chem, targ_chem) if isinstance(c, str) and c.strip()), "linear")
        return preserved, False

    # 2. Explicit chemistry declarations on candidate / criteria / TargetSpec
    # Preserve producer intent verbatim (e.g. Rosetta@3 "complex") instead of rewriting it into "linear".
    for explicit in (cand_chem, crit_chem, targ_chem):
        if isinstance(explicit, str) and explicit.strip():
            low = explicit.strip().lower()
            if low in _NON_CYCLIC_CHEMISTRIES:
                return explicit.strip(), False
            return explicit.strip(), True

    if cand_topo_cyclic is True or targ_cyclic:
        return "head_to_tail_amide", True
    if cand_topo_cyclic is False:
        return "linear", False

    # 3. Boltz preflight explicit cyclic declaration
    if isinstance(boltz_preflight, Mapping):
        exp_chains = boltz_preflight.get("expected_chains")
        has_exp_cyclic = isinstance(exp_chains, Mapping) and any(
            isinstance(v, Mapping) and (v.get("cyclic") is True or int(v.get("cyclic_period") or 0) > 0)
            for v in exp_chains.values()
        )
        has_parsed_cyclic = int(boltz_preflight.get("cyclic_period") or 0) > 0
        has_exp_bonds = bool(boltz_preflight.get("expected_bonds"))
        if has_exp_cyclic or has_parsed_cyclic or has_exp_bonds:
            return "head_to_tail_amide", True

    # 4. Method contract fallback: ONLY cyclic/macrocycle capabilities imply cyclic closure when chemistry omitted
    cap_base = str(capability or "").split("@")[0].strip().lower()
    if cap_base in _CYCLIC_CAPABILITY_BASES or "macrocycle" in cap_base or "cyclic" in cap_base:
        return "head_to_tail_amide", True

    # 5. Ordinary linear proteins omitting optional chemistry NEVER default to cyclic closure checks
    return "linear", False


def _validate_boltz_preflight_self_consistency(
    boltz_preflight: Mapping[str, Any] | None,
    parsed: sm.ParsedStructure,
    *,
    cyclic_required: bool,
    chemistry_label: str = "",
    ligand_chain_id: str | None = None,
) -> list[str]:
    """Cross-check Boltz@5 parse verification receipt for internal self-consistency AND coordinate agreement.

    Distinguishes cyclization mechanisms:
    - Head-to-tail cyclic peptides (`head_to_tail_amide`) use Boltz-2's `cyclic: true` / `cyclic_period == N`:
      when the corresponding peptide chain in `parsed_chains` has `cyclic_period > 0` matching its length,
      `parsed_bonds == []` is permitted (and Layer 3 independently verifies output coordinate closure).
    - Non-head-to-tail cyclic chemistries requiring explicit bond constraints (e.g. `disulfide`,
      `sidechain_lactam`, `thioether`) OR `cyclic_period == 0` strictly require non-empty `parsed_bonds`.
    """
    if not isinstance(boltz_preflight, Mapping):
        return []
    problems: list[str] = []
    if boltz_preflight.get("parse_graph_confirmed") is not True:
        problems.append("parse_graph_confirmed_not_true")
    if boltz_preflight.get("parser_pin_matched") is False:
        problems.append("parser_pin_mismatch")
    if boltz_preflight.get("same_sequence_entity_collision") is True:
        problems.append("same_sequence_entity_collision")
    raw_issues = [str(x) for x in (boltz_preflight.get("issues") or ()) if str(x).strip()]
    if raw_issues:
        problems.append(f"reported_issues({'; '.join(raw_issues[:3])})")

    parsed_chains = boltz_preflight.get("parsed_chains")
    parsed_bonds = boltz_preflight.get("parsed_bonds")
    exp_chains = boltz_preflight.get("expected_chains")
    exp_bonds = boltz_preflight.get("expected_bonds")

    if not isinstance(parsed_chains, list) or len(parsed_chains) == 0:
        problems.append("boltz_parsed_chains_empty")
    else:
        valid_chain_entries = [
            c for c in parsed_chains
            if (isinstance(c, Mapping) and str(c.get("name") or "").strip())
            or (isinstance(c, str) and c.strip())
        ]
        if not valid_chain_entries:
            problems.append("boltz_parsed_chains_empty")

    # Cross-check expected_chains cyclic_period against parsed_chains
    p_by_name: dict[str, Mapping[str, Any]] = {}
    if isinstance(parsed_chains, list):
        p_by_name = {
            str(c["name"]).strip(): c
            for c in parsed_chains
            if isinstance(c, Mapping) and str(c.get("name") or "").strip()
        }
    if isinstance(exp_chains, Mapping) and isinstance(parsed_chains, list):
        for cname, ec in exp_chains.items():
            if not isinstance(ec, Mapping):
                continue
            pc = p_by_name.get(str(cname).strip())
            if pc is None:
                problems.append(f"boltz_expected_chain_missing({cname})")
                continue
            exp_cp = int(ec.get("cyclic_period") or 0)
            obs_cp = int(pc.get("cyclic_period") or 0)
            if exp_cp > 0 and obs_cp != exp_cp:
                problems.append(f"boltz_cyclic_period_mismatch(chain={cname}, expected={exp_cp}, parsed={obs_cp})")

    # Cross-check parsed_chains residue identities AND cyclic_period lengths against actual output coordinates!
    valid_cyclic_period_chains: set[str] = set()
    if isinstance(parsed_chains, list) and parsed.chains:
        only_coord_ch = next(iter(parsed.chains.values())) if len(parsed.chains) == 1 else None
        for pc in parsed_chains:
            if not isinstance(pc, Mapping):
                continue
            cname = str(pc.get("name") or "").strip()
            rec_res = pc.get("residues")
            obs_cp = int(pc.get("cyclic_period") or 0)
            coord_ch = parsed.chain(cname) if cname else None
            if coord_ch is None and len(parsed_chains) == 1 and only_coord_ch is not None:
                coord_ch = only_coord_ch
            if obs_cp > 0:
                res_len_ok = True
                coord_len_ok = True
                if isinstance(rec_res, list) and rec_res and obs_cp != len(rec_res):
                    res_len_ok = False
                    problems.append(
                        f"boltz_cyclic_period_length_mismatch(chain={cname}, cyclic_period={obs_cp}, residues={len(rec_res)})"
                    )
                if coord_ch is not None and obs_cp != coord_ch.length:
                    coord_len_ok = False
                    problems.append(
                        f"boltz_cyclic_period_coord_length_mismatch(chain={cname}, cyclic_period={obs_cp}, coords={coord_ch.length})"
                    )
                if res_len_ok and coord_len_ok and (coord_ch is not None or (isinstance(rec_res, list) and len(rec_res) > 0)):
                    valid_cyclic_period_chains.add(cname)

            if not cname or not isinstance(rec_res, list) or not rec_res:
                continue
            if coord_ch is None:
                problems.append(f"boltz_parsed_chain_absent_in_coords(chain={cname})")
                continue
            exp_comps = [_norm_comp_id(x) for x in rec_res]
            obs_comps = [_norm_comp_id(r.comp_id) for r in coord_ch.residues]
            if len(exp_comps) != len(obs_comps):
                problems.append(
                    f"boltz_chain_length_conflict(chain={cname}, receipt={len(exp_comps)}, coords={len(obs_comps)})"
                )
                continue
            mismatches = [
                (pos, ec, oc)
                for pos, (ec, oc) in enumerate(zip(exp_comps, obs_comps), start=1)
                if ec != oc
            ]
            if mismatches:
                sample = ", ".join(f"{pos}:{ec}!={oc}" for pos, ec, oc in mismatches[:4])
                problems.append(
                    f"boltz_receipt_coordinate_residue_conflict(chain={cname}, {len(mismatches)}/{len(exp_comps)}: {sample})"
                )

    # Cyclization-mechanism check on `parsed_bonds` vs `cyclic_period`:
    exp_cyclic_any = isinstance(exp_chains, Mapping) and any(
        isinstance(v, Mapping) and (v.get("cyclic") is True or int(v.get("cyclic_period") or 0) > 0)
        for v in exp_chains.values()
    )
    parsed_cyclic_any = isinstance(parsed_chains, list) and any(
        isinstance(c, Mapping) and int(c.get("cyclic_period") or 0) > 0
        for c in parsed_chains
    )
    has_non_ht_exp_bonds = isinstance(exp_bonds, list) and any(
        not (
            isinstance(b, Mapping)
            and str(b.get("kind") or "").strip().lower() in ("head_to_tail_amide", "head_to_tail")
        )
        for b in exp_bonds
    )
    chem_low = str(chemistry_label or "").strip().lower()
    is_head_to_tail = chem_low in ("", "head_to_tail_amide", "head_to_tail") and not has_non_ht_exp_bonds
    needs_cyclic_constraint = bool(
        cyclic_required or exp_cyclic_any or parsed_cyclic_any or (isinstance(exp_bonds, list) and len(exp_bonds) > 0)
    )
    if needs_cyclic_constraint:
        head_to_tail_period_confirmed = False
        if is_head_to_tail:
            if ligand_chain_id and ligand_chain_id in p_by_name:
                head_to_tail_period_confirmed = ligand_chain_id in valid_cyclic_period_chains
            else:
                head_to_tail_period_confirmed = bool(valid_cyclic_period_chains)
        if not head_to_tail_period_confirmed:
            if not isinstance(parsed_bonds, list) or len(parsed_bonds) == 0:
                problems.append("boltz_cyclic_bonds_empty")

    # Cross-check parsed_bonds endpoint residue identities against actual coordinates!
    if isinstance(parsed_bonds, list) and parsed.chains:
        only_coord_ch = next(iter(parsed.chains.values())) if len(parsed.chains) == 1 else None
        for b in parsed_bonds:
            if not isinstance(b, list) or len(b) != 2:
                continue
            for ep in b:
                if not isinstance(ep, list) or len(ep) < 3:
                    continue
                b_ch = str(ep[0] or "").strip()
                try:
                    b_pos = int(ep[1])
                except (TypeError, ValueError):
                    continue
                b_comp = _norm_comp_id(ep[2])
                coord_ch = parsed.chain(b_ch)
                if coord_ch is None and only_coord_ch is not None:
                    coord_ch = only_coord_ch
                if coord_ch is None or not (1 <= b_pos <= coord_ch.length):
                    problems.append(f"boltz_bond_endpoint_out_of_range({b_ch}:{b_pos})")
                    continue
                obs_comp = _norm_comp_id(coord_ch.residues[b_pos - 1].comp_id)
                if b_comp and obs_comp and b_comp != obs_comp:
                    problems.append(
                        f"boltz_bond_residue_conflict({b_ch}:{b_pos} receipt={b_comp} != coords={obs_comp})"
                    )

    return problems


def _collect_layer2_model_actual_read(
    staged_files: Mapping[str, tuple[Path, str]],
    staged_docs: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Inspect model-read telemetry from staged outputs:
    - Boltz@5 preflight (`boltz-parse-verification.json`)
    - AF3 actual `modelSeeds`, templates, unique `(seed, sample)` conformer dedup
    - MSA actual read counts (`n_msa`, `msa_depth`, `use_template`)
    """
    layer2: dict[str, Any] = {
        "boltz_preflight": None,
        "af3_sampling": None,
        "msa_actual_read": None,
    }
    # 1. Boltz@5 parse preflight (`boltz-parse-verification.json`)
    for name, (fpath, sha) in staged_files.items():
        if name.endswith("boltz-parse-verification.json"):
            doc = staged_docs.get(name) or _safe_load_json_file(fpath)
            if isinstance(doc, Mapping):
                pgc = doc.get("parse_graph_confirmed")
                if pgc is None:
                    pgc = doc.get("verified", doc.get("ok"))
                parsed_chains = doc.get("parsed_chains")
                parsed_bonds = doc.get("parsed_bonds")
                explicit_bonds = doc.get("expected_bonds", doc.get("explicit_bonds"))
                issues = list(doc.get("issues") or ())
                parsed_chain_names: list[str] = []
                cyclic_periods_by_chain: dict[str, int] = {}
                if isinstance(parsed_chains, list):
                    for item in parsed_chains:
                        if isinstance(item, Mapping) and item.get("name"):
                            cname = str(item["name"])
                            parsed_chain_names.append(cname)
                            if item.get("cyclic_period") is not None:
                                try:
                                    cyclic_periods_by_chain[cname] = int(item["cyclic_period"])
                                except (TypeError, ValueError):
                                    pass
                        elif isinstance(item, str) and item.strip():
                            parsed_chain_names.append(item.strip())
                top_cyclic_period = doc.get("cyclic_period")
                if top_cyclic_period is None and cyclic_periods_by_chain:
                    non_zero = [v for v in cyclic_periods_by_chain.values() if v > 0]
                    top_cyclic_period = non_zero[0] if non_zero else 0
                layer2["boltz_preflight"] = {
                    "schema": doc.get("schema"),
                    "file": name,
                    "sha256": sha,
                    "parse_graph_confirmed": bool(pgc) if pgc is not None else None,
                    "verified": bool(pgc) if pgc is not None else None,
                    "parser_pin_matched": doc.get("parser_pin_matched"),
                    "same_sequence_entity_collision": doc.get("same_sequence_entity_collision"),
                    "parsed_chains": parsed_chains,
                    "parsed_chain_names": parsed_chain_names,
                    "parsed_bonds": parsed_bonds,
                    "expected_chains": doc.get("expected_chains"),
                    "expected_bonds": explicit_bonds,
                    "explicit_bonds": explicit_bonds,
                    "proxy_substitutions": doc.get("proxy_substitutions"),
                    "cyclic_period": top_cyclic_period,
                    "cyclic_periods_by_chain": cyclic_periods_by_chain,
                    "issues": issues,
                }
        elif name.endswith(("inference.json", "search.json")):
            doc = _safe_load_json_file(fpath)
            if doc:
                # MSA telemetry
                if any(k in doc for k in ("n_msa", "msa_depth", "msa_sequences", "template_count", "use_template")):
                    layer2["msa_actual_read"] = {
                        "file": name,
                        "sha256": sha,
                        "n_msa": doc.get("n_msa", doc.get("msa_depth", doc.get("msa_sequences"))),
                        "template_count": doc.get("template_count", doc.get("templates_used")),
                        "use_template": doc.get("use_template"),
                    }
                # AF3 actual seeds / templates
                if any(k in doc for k in ("modelSeeds", "model_seeds", "seeds", "num_samples", "samples")):
                    layer2["af3_sampling"] = {
                        "file": name,
                        "sha256": sha,
                        "model_seeds": doc.get("modelSeeds", doc.get("model_seeds", doc.get("seeds"))),
                        "templates_used": doc.get("templates_used", doc.get("template_count")),
                    }

    # 2. Unique (seed, sample) conformer deduplication across staged structure files
    conformer_hashes: dict[str, list[str]] = {}
    for name, (fpath, sha) in sorted(staged_files.items()):
        low = name.lower()
        if low.endswith((".cif", ".pdb")) and ("seed" in low or "sample" in low or low.startswith("structures/")):
            conformer_hashes.setdefault(sha, []).append(name)
    if conformer_hashes:
        total_files = sum(len(v) for v in conformer_hashes.values())
        unique_conformers = len(conformer_hashes)
        duplicates = {sha: names for sha, names in conformer_hashes.items() if len(names) > 1}
        af3_info = dict(layer2["af3_sampling"] or {})
        af3_info.update({
            "conformer_file_count": total_files,
            "unique_conformer_count": unique_conformers,
            "duplicate_conformer_groups": [
                {"sha256": sha, "files": names} for sha, names in sorted(duplicates.items())
            ],
        })
        layer2["af3_sampling"] = af3_info

    # Check embedded chemical_identity / model_identity in cohort doc as supplemental layer-2 signal
    cohort = staged_docs.get("candidate-cohort.json")
    if isinstance(cohort, Mapping):
        produced_by = cohort.get("produced_by")
        if isinstance(produced_by, Mapping):
            layer2["produced_by_summary"] = {
                "capability": produced_by.get("capability"),
                "env_id": produced_by.get("env_id"),
                "randomness": produced_by.get("randomness"),
            }
    return layer2


def _infer_ligand_and_receptor_chains(
    struct: sm.ParsedStructure,
    *,
    locked_receptors: Mapping[str, str],
    chain_mapping: Mapping[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    """Identify (receptor_chain_id, ligand_chain_id) cleanly without guessing over explicit mappings."""
    if not struct.chains:
        return None, None
    rec_id: str | None = None
    lig_id: str | None = None
    if isinstance(chain_mapping, Mapping):
        rec_cands = chain_mapping.get("receptor_chains") or chain_mapping.get("locked_receptor_chains") or []
        if isinstance(rec_cands, str):
            rec_cands = [rec_cands]
        for c in rec_cands:
            if struct.chain(str(c)) is not None:
                rec_id = struct.chain(str(c)).chain_id  # type: ignore[union-attr]
                break
        bc = chain_mapping.get("binder_chain") or chain_mapping.get("ligand_chain")
        if bc and struct.chain(str(bc)) is not None:
            lig_id = struct.chain(str(bc)).chain_id  # type: ignore[union-attr]

    if rec_id is None and locked_receptors:
        for ch_id in locked_receptors:
            if struct.chain(ch_id) is not None:
                rec_id = struct.chain(ch_id).chain_id  # type: ignore[union-attr]
                break

    if len(struct.chains) == 1:
        only_id = next(iter(struct.chains))
        if rec_id == only_id:
            return rec_id, None
        return None, only_id

    if rec_id is None:
        # Multi-chain fallback: longest chain is receptor, shortest remaining is ligand
        ordered = sorted(struct.chains.values(), key=lambda c: c.length)
        lig_id = lig_id or ordered[0].chain_id
        rec_id = ordered[-1].chain_id if ordered[-1].chain_id != lig_id else None
    elif lig_id is None:
        others = [c for cid, c in struct.chains.items() if cid != rec_id]
        if others:
            lig_id = min(others, key=lambda c: c.length).chain_id
    return rec_id, lig_id


def verify_staged_job_outputs(
    *,
    conn: sqlite3.Connection | None,
    run_id: str,
    job_id: str,
    capability: str,
    admission: Mapping[str, Any] | None,
    staged_files: Mapping[str, tuple[Path, str]],
    staged_docs: Mapping[str, Mapping[str, Any]],
    explicit_reference_structure: Path | None = None,
    explicit_target_spec: Mapping[str, Any] | None = None,
    explicit_criteria: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run three-layer scientific verification strictly OUTSIDE SQLite write transactions.

    Parameters
    ----------
    staged_files : mapping from output_name -> (finalized_staged_path, sha256)
    staged_docs  : mapping from output_name -> parsed JSON document (e.g. `candidate-cohort.json`)
    """
    if conn is not None and conn.in_transaction:
        raise RuntimeError("Scientific verification and coordinate recomputation MUST run outside SQLite write transactions")

    # ── Layer 1: Frozen Intent ──────────────────────────────────────────────────
    assets = ArtifactService(conn) if conn is not None else None
    input_pins: dict[str, dict[str, Any]] = {}
    if isinstance(admission, Mapping):
        for inp in admission.get("inputs") or ():
            if isinstance(inp, Mapping) and inp.get("role"):
                input_pins[str(inp["role"])] = dict(inp)

    target_spec_doc: Mapping[str, Any] | None = explicit_target_spec
    criteria_doc: Mapping[str, Any] | None = explicit_criteria
    ref_struct_parsed: sm.ParsedStructure | None = None
    ref_struct_sha: str | None = None

    if target_spec_doc is None and assets is not None and "target_spec" in input_pins:
        try:
            ts_pin = input_pins["target_spec"]
            target_spec_doc = json.loads(assets.read_bytes(ts_pin["artifact_ref"], expected_sha256=ts_pin["sha256"]))
        except Exception:
            target_spec_doc = None

    if criteria_doc is None and assets is not None and "evaluation_criteria" in input_pins:
        try:
            ec_pin = input_pins["evaluation_criteria"]
            criteria_doc = json.loads(assets.read_bytes(ec_pin["artifact_ref"], expected_sha256=ec_pin["sha256"]))
        except Exception:
            criteria_doc = None
    if criteria_doc is None and isinstance(target_spec_doc, Mapping) and isinstance(target_spec_doc.get("evaluation_criteria"), Mapping):
        criteria_doc = target_spec_doc["evaluation_criteria"]

    if explicit_reference_structure is not None and explicit_reference_structure.is_file():
        ref_struct_sha = _sha256_file(explicit_reference_structure)
        try:
            ref_struct_parsed = sm.parse_structure_file(explicit_reference_structure)
        except Exception:
            ref_struct_parsed = None
    elif assets is not None:
        for role_name in ("structure", "reference_structure", "input_structure"):
            if role_name in input_pins:
                pin = input_pins[role_name]
                try:
                    raw_bytes = assets.read_bytes(pin["artifact_ref"], expected_sha256=pin["sha256"])
                    ref_struct_sha = pin["sha256"]
                    ref_struct_parsed = sm.parse_structure_text(raw_bytes.decode("utf-8", errors="replace"))
                    break
                except Exception:
                    pass

    target_intent = _extract_target_intent(target_spec_doc)
    criteria_intent = _extract_criteria_intent(criteria_doc)

    # Load bound prepared target structure (e.g., prepared-target.cif) for unified residue resolution
    bound_target_struct: sm.ParsedStructure | None = None
    if assets is not None and conn is not None and isinstance(target_spec_doc, Mapping):
        ts_struct = target_spec_doc.get("structure")
        ts_sha_hint = str(ts_struct.get("sha256") or "").strip() if isinstance(ts_struct, Mapping) else ""
        if ts_sha_hint:
            try:
                trow = conn.execute(
                    """SELECT artifact_ref, sha256, rel_path FROM artifacts
                       WHERE run_id=? AND sha256=? AND published=1
                         AND (rel_path LIKE '%.cif' OR rel_path LIKE '%.pdb' OR kind='mmcif_structure')
                       ORDER BY rowid ASC LIMIT 1""",
                    (run_id, ts_sha_hint),
                ).fetchone()
                if trow:
                    tbytes = assets.read_bytes(trow[0], expected_sha256=trow[1])
                    bound_target_struct = sm.parse_structure_text(
                        tbytes.decode("utf-8", errors="replace"),
                        source_path=str(trow[2]),
                        strip_origin_sidechains=False,
                    )
            except Exception:
                bound_target_struct = None
    if bound_target_struct is None and ref_struct_parsed is not None:
        bound_target_struct = ref_struct_parsed

    # Resolve bound TargetSpec & EvaluationCriteria SHA-256 for Layer 1 and eligibility rows
    target_spec_sha_bound = (
        str(input_pins.get("target_spec", {}).get("sha256") or "").strip()
        or (str(target_spec_doc.get("target_spec_sha256") or "").strip() if isinstance(target_spec_doc, Mapping) else "")
        or None
    )
    criteria_sha_bound_default = str(input_pins.get("evaluation_criteria", {}).get("sha256") or "").strip()
    if not criteria_sha_bound_default and isinstance(explicit_criteria, Mapping):
        criteria_sha_bound_default = str(
            explicit_criteria.get("criteria_sha256")
            or explicit_criteria.get("evaluation_criteria_sha256")
            or ""
        ).strip()
        if not criteria_sha_bound_default:
            criteria_sha_bound_default = ids.sha256_of_obj(dict(explicit_criteria))
    if not criteria_sha_bound_default and isinstance(criteria_doc, Mapping):
        criteria_sha_bound_default = str(
            criteria_doc.get("criteria_sha256")
            or criteria_doc.get("evaluation_criteria_sha256")
            or ""
        ).strip()
        if not criteria_sha_bound_default:
            criteria_sha_bound_default = ids.sha256_of_obj(dict(criteria_doc))

    cohort_doc_preview = staged_docs.get("candidate-cohort.json")
    if cohort_doc_preview is None and "candidate-cohort.json" in staged_files:
        cohort_doc_preview = _safe_load_json_file(staged_files["candidate-cohort.json"][0])
    if not criteria_sha_bound_default and isinstance(cohort_doc_preview, Mapping):
        top_csha = str(
            cohort_doc_preview.get("evaluation_criteria_sha256")
            or cohort_doc_preview.get("criteria_sha256")
            or ""
        ).strip()
        if _is_hex_sha256(top_csha):
            criteria_sha_bound_default = top_csha.lower()

    layer1 = {
        "input_pins": {
            role: {"artifact_ref": pin.get("artifact_ref"), "sha256": pin.get("sha256")}
            for role, pin in sorted(input_pins.items())
        },
        "target_id": target_intent["target_id"],
        "target_spec_sha256": target_spec_sha_bound,
        "evaluation_criteria_sha256": criteria_sha_bound_default or None,
        "locked_receptor_chains": sorted(target_intent["locked_receptors"].keys()),
        "hotspot_count": len(target_intent["hotspots"]),
        "chemistry": criteria_intent["chemistry"] or target_intent["chemistry"],
        "bond_range_angstrom": list(criteria_intent["bond_range_angstrom"]) if criteria_intent["bond_range_angstrom"] else None,
        "min_hotspot_hits": criteria_intent["min_hotspot_hits"],
        "reference_structure_sha256": ref_struct_sha,
    }

    # ── Schema Validation (Draft 2020-12) ───────────────────────────────────────
    # Known native outputs of Rosetta@3, AP.Novo@4, and RFD4 undergo deterministic in-memory
    # view translation in `handoff_adapters` WITHOUT altering archived bytes or `science_io.schema.json`.
    schema_checks: list[dict[str, Any]] = []
    all_schema_errors: list[str] = []
    for name, doc in sorted(staged_docs.items()):
        doc_for_val, adapter_meta = handoff_adapters.adapt_output_document_for_validation(capability, name, doc)
        res = validate_science_io_document(doc_for_val)
        if res["checked"]:
            entry_chk = {"output_name": name, **res}
            if adapter_meta is not None:
                entry_chk["handoff_adapter"] = adapter_meta
            schema_checks.append(entry_chk)
            if not res["valid"]:
                all_schema_errors.extend(f"{name}: {e}" for e in res["errors"])
    # Also validate JSON files in staged_files that declare a science_io schema
    for name, (fpath, _) in sorted(staged_files.items()):
        if name in staged_docs or not name.endswith(".json"):
            continue
        doc = _safe_load_json_file(fpath)
        if doc is not None:
            doc_for_val, adapter_meta = handoff_adapters.adapt_output_document_for_validation(capability, name, doc)
            res = validate_science_io_document(doc_for_val)
            if res["checked"]:
                entry_chk = {"output_name": name, **res}
                if adapter_meta is not None:
                    entry_chk["handoff_adapter"] = adapter_meta
                schema_checks.append(entry_chk)
                if not res["valid"]:
                    all_schema_errors.extend(f"{name}: {e}" for e in res["errors"])

    _SETTLE_VERIFICATION_STATS["verified_jobs"] += 1
    _SETTLE_VERIFICATION_STATS["schema_docs_checked"] += len(schema_checks)

    schema_validation = {
        "valid": len(all_schema_errors) == 0,
        "checked_count": len(schema_checks),
        "checks": schema_checks,
        "errors": all_schema_errors[:30],
    }

    # ── Layer 2: Model Actual-Read Receipts ─────────────────────────────────────
    layer2 = _collect_layer2_model_actual_read(staged_files, staged_docs)

    # ── Layer 3: Independent Coordinate Recomputation (`gx_struct_math`) ────────
    cohort_doc = cohort_doc_preview

    # Build lookup of candidate verdicts/metadata strictly by declared structure SHA & explicit filename
    cand_by_sha: dict[str, list[dict[str, Any]]] = {}
    cand_by_basename: dict[str, list[dict[str, Any]]] = {}
    cand_list: list[dict[str, Any]] = []
    if isinstance(cohort_doc, Mapping):
        for idx, c in enumerate(cohort_doc.get("candidates") or ()):
            if not isinstance(c, Mapping):
                continue
            cd = dict(c)
            cd.setdefault("_index", idx)
            primary_decl_sha, all_decl_shas = _candidate_declared_shas(cd)
            cd["_primary_declared_sha"] = primary_decl_sha
            cd["_all_declared_shas"] = all_decl_shas
            s_obj = cd.get("structure") if isinstance(cd.get("structure"), Mapping) else {}
            bnames: set[str] = set()
            for pfield in (s_obj.get("path"), s_obj.get("artifact_ref"), cd.get("structure_path")):
                if isinstance(pfield, str) and pfield.strip():
                    bname = Path(pfield.strip()).name
                    if bname:
                        bnames.add(bname)
                        cand_by_basename.setdefault(bname, []).append(cd)
            cd["_basenames"] = bnames
            cand_list.append(cd)
            for dsha in sorted(all_decl_shas):
                cand_by_sha.setdefault(dsha, []).append(cd)

    matched_cand_indices: set[int] = set()
    sha_mismatched_cand_indices: set[int] = set()

    struct_reports: list[dict[str, Any]] = []
    eligibility_rows: list[dict[str, Any]] = []
    total_chiral_inversions = 0
    total_receptor_mutations = 0
    total_origin_unplaced_sc = 0
    total_cross_clashes = 0

    # Identify structure outputs to independently inspect
    struct_outputs = [
        (name, fpath, sha)
        for name, (fpath, sha) in sorted(staged_files.items())
        if name.lower().endswith((".cif", ".pdb", ".mmcif"))
    ]
    all_staged_struct_shas = {str(sha).lower() for _, _, sha in struct_outputs}

    bond_range = criteria_intent["bond_range_angstrom"]
    clash_cutoff = criteria_intent["clash_cutoff_angstrom"]
    contact_cutoff = criteria_intent["contact_cutoff_angstrom"]
    min_hs = criteria_intent["min_hotspot_hits"]
    chain_mapping = cohort_doc.get("chain_mapping") if isinstance(cohort_doc, Mapping) else None
    if chain_mapping is None and isinstance(cohort_doc, Mapping):
        sp = cohort_doc.get("scoring_protocol")
        if isinstance(sp, Mapping) and isinstance(sp.get("chain_mapping"), Mapping):
            sp_cm = sp["chain_mapping"]
            chain_mapping = {
                "receptor_chains": [sp_cm["target"]] if sp_cm.get("target") else [],
                "binder_chain": sp_cm.get("binder"),
            }

    boltz_preflight = layer2.get("boltz_preflight") if isinstance(layer2.get("boltz_preflight"), Mapping) else None

    for out_name, fpath, sha in struct_outputs:
        _SETTLE_VERIFICATION_STATS["coordinate_files_scanned"] += 1
        sha_low = str(sha).lower()
        try:
            parsed = sm.parse_structure_file(fpath)
        except Exception as exc:
            struct_reports.append({
                "output_name": out_name,
                "sha256": sha,
                "parse_ok": False,
                "error": str(exc),
            })
            member_id = Path(out_name).stem
            for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                eligibility_rows.append({
                    "member_id": str(member_id),
                    "structure_sha256": sha,
                    "criteria_sha256": criteria_sha_bound_default,
                    "output_name": out_name,
                    "downstream_purpose": purpose,
                    "eligibility_status": "INELIGIBLE_UNASSESSED",
                    "reason": f"structure_parse_failed({exc})",
                    "missing_dimensions": ["structure_parse"],
                    "verified_dimensions": [],
                })
            continue

        if not parsed.chains:
            struct_reports.append({
                "output_name": out_name,
                "sha256": sha,
                "parse_ok": False,
                "error": "empty_structure_zero_atoms",
            })
            member_id = Path(out_name).stem
            for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                eligibility_rows.append({
                    "member_id": str(member_id),
                    "structure_sha256": sha,
                    "criteria_sha256": criteria_sha_bound_default,
                    "output_name": out_name,
                    "downstream_purpose": purpose,
                    "eligibility_status": "INELIGIBLE_REJECTED",
                    "reason": "empty_structure_zero_atoms",
                    "missing_dimensions": [],
                    "verified_dimensions": [],
                })
            continue

        out_basename = Path(out_name).name
        sha_hits = cand_by_sha.get(sha_low, [])
        matched_cand: dict[str, Any] | None = None
        if len(sha_hits) == 1:
            matched_cand = sha_hits[0]
        elif len(sha_hits) > 1:
            # Prefer the candidate whose declared basename also matches out_name
            matched_cand = next((c for c in sha_hits if out_basename in (c.get("_basenames") or set())), sha_hits[0])
        sha_mismatch_detail: dict[str, Any] | None = None
        if matched_cand is None:
            by_name = cand_by_basename.get(out_basename, [])
            probe_cand: dict[str, Any] | None = None
            explicit_name_hit = False
            if len(by_name) == 1:
                probe_cand = by_name[0]
                explicit_name_hit = True
            elif len(cand_list) == 1:
                probe_cand = cand_list[0]
            if probe_cand is not None:
                decl_shas: set[str] = probe_cand.get("_all_declared_shas") or set()
                primary_decl = probe_cand.get("_primary_declared_sha")
                if decl_shas:
                    # Candidate explicitly declared structure_sha256 and it does NOT match actual file SHA!
                    # NEVER fallback-assign even when cohort has only 1 member; block ONLY this member directly.
                    other_file_matched = bool(decl_shas & all_staged_struct_shas)
                    if explicit_name_hit or not other_file_matched:
                        sha_mismatched_cand_indices.add(int(probe_cand["_index"]))
                        sha_mismatch_detail = {
                            "candidate_id": str(probe_cand.get("member_id") or probe_cand.get("candidate_id") or Path(out_name).stem),
                            "declared_structure_sha256": primary_decl or sorted(decl_shas)[0],
                            "actual_structure_sha256": sha_low,
                            "output_name": out_name,
                        }
                elif explicit_name_hit or len(struct_outputs) == 1:
                    matched_cand = probe_cand
        if matched_cand is not None:
            matched_cand_indices.add(int(matched_cand["_index"]))

        cand_cm = (matched_cand.get("chain_mapping") if isinstance(matched_cand, Mapping) else None) or chain_mapping
        rec_id, lig_id = _infer_ligand_and_receptor_chains(
            parsed,
            locked_receptors=target_intent["locked_receptors"],
            chain_mapping=cand_cm,
        )

        # Receptor conservation check against TargetSpec locked sequences (fail-closed if required chain absent!)
        rec_report = None
        rec_mutations = 0
        missing_locked_receptors: list[str] = []
        if target_intent["locked_receptors"]:
            for lock_ch, lock_seq in sorted(target_intent["locked_receptors"].items()):
                rec_ch = parsed.chain(lock_ch)
                if rec_ch is None:
                    missing_locked_receptors.append(lock_ch)
                    rec_mutations += max(1, len(lock_seq))
                else:
                    rc_one = sm.check_receptor_conservation(rec_ch, expected_sequence=lock_seq)
                    if rec_id == lock_ch or rec_report is None:
                        rec_report = rc_one
                    rec_mutations += int(rc_one.get("mutation_count") or 0) + int(rc_one.get("length_difference") or 0)
            if missing_locked_receptors and rec_report is None:
                rec_report = {
                    "conserved": False,
                    "mutation_count": rec_mutations,
                    "missing_chains": missing_locked_receptors,
                }
            total_receptor_mutations += rec_mutations

        # Determine whether cyclic closure is actually required for this structure
        cand_chem_label, cyclic_required = _resolve_closure_requirement(
            capability, target_intent, criteria_intent, matched_cand, boltz_preflight
        )
        boltz_problems = _validate_boltz_preflight_self_consistency(
            boltz_preflight,
            parsed,
            cyclic_required=cyclic_required,
            chemistry_label=cand_chem_label,
            ligand_chain_id=lig_id,
        )
        boltz_preflight_failed = bool(boltz_problems)

        # Ligand (or single-chain linear protein) chirality, closure, masking, clashes & hotspots
        chirality_rep = None
        closure_rep = None
        clash_rep = None
        lig_summary = None
        chiral_inv = 0
        proxy_subs = 0
        origin_sc = 0
        valid_bb_frac = None
        valid_sc_frac = None

        # For single-chain linear protein QC where the sole chain IS the target (no binder chain declared),
        # inspect backbone/sidechain completeness & chirality on that chain instead of failing ligand_unresolved.
        single_chain_target_only = bool(
            lig_id is None
            and rec_id is not None
            and len(parsed.chains) == 1
            and not cyclic_required
            and not target_intent.get("binder_chains")
        )
        eval_chain_id = lig_id or (rec_id if single_chain_target_only else None)

        if eval_chain_id and parsed.chain(eval_chain_id) is not None:
            lig_ch = parsed.chain(eval_chain_id)
            assert lig_ch is not None
            valid_bb_frac = lig_ch.valid_backbone_fraction
            valid_sc_frac = lig_ch.valid_sidechain_atom_fraction
            origin_sc = lig_ch.origin_unplaced_sidechain_atoms
            total_origin_unplaced_sc += origin_sc

            # Find reference chain if reference structure is available
            ref_lig_ch = None
            if ref_struct_parsed is not None:
                ref_rec_id, ref_lig_id = _infer_ligand_and_receptor_chains(
                    ref_struct_parsed, locked_receptors=target_intent["locked_receptors"]
                )
                ref_pick = ref_rec_id if single_chain_target_only else ref_lig_id
                if ref_pick:
                    cand_ref = ref_struct_parsed.chain(ref_pick)
                    if cand_ref is not None and cand_ref.length == lig_ch.length:
                        ref_lig_ch = cand_ref

            chirality_rep = sm.check_chirality(
                lig_ch,
                ref_chain=ref_lig_ch,
                declared_chiralities=target_intent["declared_chiralities"],
            )
            chiral_inv = int(chirality_rep["inverted_centers"])
            proxy_subs = int(chirality_rep["proxy_residue_substitution_count"])
            total_chiral_inversions += chiral_inv

            cand_ce = (
                matched_cand.get("closure_endpoints")
                if isinstance(matched_cand, Mapping) and isinstance(matched_cand.get("closure_endpoints"), Mapping)
                else {}
            )
            ep_a = cand_ce.get("endpoint_a") or cand_ce.get("a") or target_intent.get("endpoint_a")
            ep_b = cand_ce.get("endpoint_b") or cand_ce.get("b") or target_intent.get("endpoint_b")
            cap_base_l = str(capability or "").split("@")[0].lower()
            is_raw_backbone_gen = cap_base_l in (
                "rfd4-macrocycle-design", "rfd4-binder-design",
                "macrocycle-boltzgen-generate", "rfpeptides-macrocycle-design",
            )
            require_conn_here = cyclic_required and (not is_raw_backbone_gen)
            if isinstance(criteria_doc, Mapping):
                gdim = (criteria_doc.get("dimensions") or {}).get("geometry") or {}
                if isinstance(gdim, Mapping) and gdim.get("require_struct_conn") is not None:
                    require_conn_here = bool(gdim["require_struct_conn"]) and cyclic_required
            closure_rep = sm.check_specified_closure(
                parsed,
                eval_chain_id,
                chemistry=str(cand_chem_label if cyclic_required else "linear"),
                endpoint_a=ep_a,
                endpoint_b=ep_b,
                bond_range_angstrom=bond_range,
                require_struct_conn=require_conn_here,
            )
            if isinstance(closure_rep, dict) and not cyclic_required and cand_chem_label.lower() != "linear":
                closure_rep["producer_chemistry"] = cand_chem_label

            clash_rep = sm.check_clashes_and_hotspots(
                parsed,
                ligand_chain_id=eval_chain_id,
                receptor_chain_id=None if single_chain_target_only else rec_id,
                hotspots=target_intent["hotspots"],
                clash_cutoff_angstrom=clash_cutoff,
                hotspot_contact_cutoff_angstrom=contact_cutoff,
                min_hotspot_hits=min_hs,
                target_spec=target_spec_doc,
                reference_structure=bound_target_struct,
            )
            total_cross_clashes += int(clash_rep["cross_interface_severe_clash_count"])
            lig_summary = {
                "chain_id": eval_chain_id,
                "length": lig_ch.length,
                "sequence": lig_ch.sequence,
                "comp_ids": lig_ch.comp_ids,
                "valid_backbone_fraction": valid_bb_frac,
                "valid_sidechain_atom_fraction": valid_sc_frac,
                "origin_unplaced_sidechain_atoms": origin_sc,
                "occupancy_zero_backbone_atoms": lig_ch.occupancy_zero_backbone_atoms,
                "all_atom_assessable": lig_ch.all_atom_assessable,
            }

        struct_reports.append({
            "output_name": out_name,
            "sha256": sha,
            "parse_ok": True,
            "receptor_chain": rec_id,
            "ligand_chain": lig_id,
            "cyclic_required": cyclic_required,
            "resolved_chemistry": cand_chem_label,
            "structure_sha_mismatch": sha_mismatch_detail,
            "boltz_self_consistency_issues": boltz_problems,
            "ligand_summary": lig_summary,
            "receptor_conservation": rec_report,
            "chirality": {k: v for k, v in chirality_rep.items() if k != "per_residue"} if chirality_rep else None,
            "closure": closure_rep,
            "clashes_and_hotspots": (
                {k: v for k, v in clash_rep.items() if k not in ("hotspot_details", "intra_ring_clashes")}
                if clash_rep
                else None
            ),
        })

        # Compute consumption eligibility for this exact (member_id, structure_sha256, downstream_purpose)
        if sha_mismatch_detail is not None:
            member_id = sha_mismatch_detail["candidate_id"]
        else:
            member_id = (
                (matched_cand.get("member_id") or matched_cand.get("candidate_id"))
                if isinstance(matched_cand, Mapping)
                else None
            ) or Path(out_name).stem
        verdicts = matched_cand.get("verdicts") if isinstance(matched_cand, Mapping) and isinstance(matched_cand.get("verdicts"), Mapping) else {}
        plugin_overall = str(verdicts.get("overall_verdict") or "").upper()
        chem_id = matched_cand.get("chemical_identity") if isinstance(matched_cand, Mapping) and isinstance(matched_cand.get("chemical_identity"), Mapping) else {}
        chem_proxy_fail = (
            chem_id.get("confirmed") is False
            or int(chem_id.get("proxy_substitution_count") or 0) > 0
            or chem_id.get("same_sequence_entity_collision") is True
        )

        # Determine purpose-aware fail-closed eligibility for general_downstream and backbone_downstream
        cand_lin = (
            matched_cand.get("evaluation_lineage")
            if isinstance(matched_cand, Mapping) and isinstance(matched_cand.get("evaluation_lineage"), Mapping)
            else {}
        )
        criteria_sha_bound = (
            str(
                cand_lin.get("evaluation_criteria_sha256")
                or (matched_cand.get("criteria_sha256") if isinstance(matched_cand, Mapping) else "")
                or layer1.get("evaluation_criteria_sha256")
                or ""
            ).strip()
        )
        closure_verdict = str((closure_rep or {}).get("verdict") or "").upper()
        closure_chem = str((closure_rep or {}).get("chemistry") or "").lower()
        closure_required = bool(cyclic_required and closure_rep is not None and closure_chem not in ("", "linear"))
        closure_failed = bool(closure_required and closure_verdict == "FAIL")
        closure_unassessed = bool(closure_required and closure_verdict == "UNASSESSED")
        bb_clash_failed = bool(clash_rep and clash_rep.get("backbone_clash_status") == "FAIL")
        lig_all_atom_ok = bool(lig_summary and lig_summary.get("all_atom_assessable") is True)
        missing_dims: list[str] = []
        verified_dims: list[str] = []
        if rec_report is not None and rec_mutations == 0:
            verified_dims.append("receptor_conservation")
        if chirality_rep is not None and chiral_inv == 0:
            verified_dims.append("chirality")
        if closure_rep is not None and (closure_verdict == "PASS" or not closure_required):
            verified_dims.append("closure")
        if not schema_validation["valid"]:
            missing_dims.append("schema_validation")
        if eval_chain_id is None:
            missing_dims.append("ligand_chain_unresolved")
        if closure_unassessed:
            missing_dims.append("closure_endpoints")
        if lig_summary is not None and not lig_all_atom_ok:
            missing_dims.append("all_atom_sidechains")

        if (
            sha_mismatch_detail is not None
            or chiral_inv > 0
            or rec_mutations > 0
            or proxy_subs > 0
            or chem_proxy_fail
            or boltz_preflight_failed
        ):
            reasons = []
            if sha_mismatch_detail is not None:
                reasons.append(
                    f"declared_structure_sha_mismatch(candidate={sha_mismatch_detail['candidate_id']}, "
                    f"expected={sha_mismatch_detail['declared_structure_sha256'][:12]}, "
                    f"actual={sha_mismatch_detail['actual_structure_sha256'][:12]})"
                )
            if chiral_inv > 0:
                reasons.append(f"chiral_volume_sign_inversion({chiral_inv}/{chirality_rep['evaluated_centers'] if chirality_rep else '?'})")
            if proxy_subs > 0 or chem_proxy_fail:
                reasons.append(f"chemical_identity_or_proxy_contradiction(proxy_subs={proxy_subs})")
            if rec_mutations > 0:
                reasons.append(
                    f"locked_receptor_mutated({rec_mutations}"
                    + (f"; missing={missing_locked_receptors}" if missing_locked_receptors else "")
                    + ")"
                )
            if boltz_preflight_failed:
                reasons.append(
                    f"boltz_parse_verification_failed({'; '.join(boltz_problems[:4])})"
                )
            reason_str = "; ".join(reasons)
            gen_status = "INELIGIBLE_CONTRADICTED"
            bb_status = "INELIGIBLE_CONTRADICTED"
        elif plugin_overall in ("REJECTED", "CONTRADICTED"):
            reason_str = f"plugin_verdict={plugin_overall} ({'; '.join(verdicts.get('rejection_reasons') or ()) or 'rejected'})"
            gen_status = "INELIGIBLE_CONTRADICTED" if plugin_overall == "CONTRADICTED" else "INELIGIBLE_REJECTED"
            bb_status = gen_status
        elif closure_failed:
            c_reasons = []
            if not (closure_rep or {}).get("bond_length_in_range"):
                c_reasons.append(f"closure_bond_out_of_range({(closure_rep or {}).get('bond_length_angstrom')})")
            if (closure_rep or {}).get("struct_conn_ok") is False:
                c_reasons.append("missing_required_struct_conn")
            if (closure_rep or {}).get("residual_oxt_present"):
                c_reasons.append("residual_oxt_present")
            reason_str = "; ".join(c_reasons) or "closure_geometry_failed"
            gen_status = "INELIGIBLE_REJECTED"
            bb_status = "INELIGIBLE_REJECTED"
        elif bb_clash_failed:
            reason_str = f"intra_ring_backbone_clashes({clash_rep.get('intra_ring_backbone_clash_count')})"
            gen_status = "INELIGIBLE_REJECTED"
            bb_status = "INELIGIBLE_REJECTED"
        elif not schema_validation["valid"]:
            reason_str = f"schema_validation_failed({'; '.join(schema_validation['errors'][:3])})"
            gen_status = "INELIGIBLE_UNASSESSED"
            bb_status = "INELIGIBLE_UNASSESSED"
        elif eval_chain_id is None:
            reason_str = "required_ligand_chain_unresolved"
            gen_status = "INELIGIBLE_UNASSESSED"
            bb_status = "INELIGIBLE_UNASSESSED"
        elif closure_unassessed:
            reason_str = f"closure_unassessed({(closure_rep or {}).get('reason') or closure_chem})"
            gen_status = "INELIGIBLE_UNASSESSED"
            bb_status = "INELIGIBLE_UNASSESSED"
        elif plugin_overall in ("INSUFFICIENT_EVIDENCE", "UNASSESSED"):
            reason_str = f"plugin_verdict={plugin_overall} ({'; '.join(verdicts.get('insufficient_evidence_reasons') or ()) or 'insufficient_evidence'})"
            gen_status = "INELIGIBLE_UNASSESSED"
            bb_status = "INELIGIBLE_UNASSESSED"
        elif valid_sc_frac is not None and valid_sc_frac == 0.0 and (valid_bb_frac or 0.0) >= 0.99:
            # Legitimate backbone-only intermediate (conserved intact backbone, only sidechains unplaced):
            # eligible ONLY for backbone_downstream, blocked for general all-atom downstream!
            reason_str = (
                f"unplaced_sidechains(origin={origin_sc}); valid_backbone_fraction={valid_bb_frac}; "
                "all_atom_clash=UNASSESSED; eligible for backbone_downstream only"
            )
            gen_status = "BACKBONE_ONLY_ELIGIBLE"
            bb_status = "BACKBONE_ONLY_ELIGIBLE"
        elif lig_summary is not None and not lig_all_atom_ok:
            reason_str = (
                f"incomplete_sidechain_atoms(valid_sidechain_atom_fraction={valid_sc_frac}); "
                "all_atom_clash=UNASSESSED"
            )
            gen_status = "INELIGIBLE_UNASSESSED"
            bb_status = "BACKBONE_ONLY_ELIGIBLE" if (valid_bb_frac or 0.0) >= 0.99 else "INELIGIBLE_UNASSESSED"
        else:
            reason_str = "verified_eligible"
            gen_status = "ELIGIBLE"
            bb_status = "ELIGIBLE"

        for purpose, status in (
            (consumption_gate.PURPOSE_GENERAL, gen_status),
            (consumption_gate.PURPOSE_BACKBONE, bb_status),
        ):
            eligibility_rows.append({
                "member_id": str(member_id),
                "structure_sha256": sha,
                "criteria_sha256": criteria_sha_bound,
                "output_name": out_name,
                "downstream_purpose": purpose,
                "eligibility_status": status,
                "reason": reason_str,
                "missing_dimensions": list(missing_dims),
                "verified_dimensions": list(verified_dims),
            })

    # Strict single-candidate isolation for unmatched cohort members in a structural cohort:
    # If candidate B in a structural batch declared an unmatched structure SHA or lacks coordinates
    # altogether, block ONLY B with an explicit per-member reason (never tainting healthy sibling A,
    # and never substituting outer candidate-cohort.json SHA to let a coordinate-less member pass).
    if struct_outputs and cand_list:
        for cand in cand_list:
            cidx = int(cand["_index"])
            if cidx in matched_cand_indices or cidx in sha_mismatched_cand_indices:
                continue
            mid = str(cand.get("member_id") or cand.get("candidate_id") or f"cand-{cidx:03d}")
            primary_decl = cand.get("_primary_declared_sha")
            c_lin = cand.get("evaluation_lineage") if isinstance(cand.get("evaluation_lineage"), Mapping) else {}
            c_crit = str(
                c_lin.get("evaluation_criteria_sha256")
                or cand.get("criteria_sha256")
                or layer1.get("evaluation_criteria_sha256")
                or ""
            ).strip()
            if primary_decl:
                status = "INELIGIBLE_CONTRADICTED"
                s_sha_val = str(primary_decl)
                reason_val = (
                    f"declared_structure_sha_missing_or_mismatch(candidate={mid}, "
                    f"expected={str(primary_decl)[:12]})"
                )
                missing_d = ["structure_sha_match"]
            else:
                status = "INELIGIBLE_UNASSESSED"
                s_sha_val = ""
                reason_val = f"missing_structure_coordinates(candidate={mid})"
                missing_d = ["structure_coordinates"]
            for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                eligibility_rows.append({
                    "member_id": mid,
                    "structure_sha256": s_sha_val,
                    "criteria_sha256": c_crit,
                    "output_name": "candidate-cohort.json",
                    "downstream_purpose": purpose,
                    "eligibility_status": status,
                    "reason": reason_val,
                    "missing_dimensions": list(missing_d),
                    "verified_dimensions": [],
                })

    # Also check MPNN / sequence-design cohorts that have no structure outputs for receptor mutations
    # (including legacy MPNN@1 slash-delimited `seqA/seqB` format, even when schema_valid == False!).
    if not struct_outputs and isinstance(cohort_doc, Mapping):
        cohort_file_sha = staged_files["candidate-cohort.json"][1] if "candidate-cohort.json" in staged_files else None
        model_id_meta = (
            (cohort_doc.get("produced_by") or {}).get("model_identity")
            if isinstance(cohort_doc.get("produced_by"), Mapping)
            else {}
        )
        designed_chains_str = str((model_id_meta or {}).get("designed_chains") or "")
        declared_chain_order = [c.strip() for c in designed_chains_str.split(",") if c.strip()]
        ts_entity_order = [
            str(e.get("chain") or "").strip()
            for e in (target_spec_doc.get("entities") or ())
            if isinstance(e, Mapping) and str(e.get("chain") or "").strip()
        ] if isinstance(target_spec_doc, Mapping) else []

        for idx, cand in enumerate(cand_list):
            member_id = str(cand.get("member_id") or cand.get("candidate_id") or f"cand-{idx:03d}")
            verdicts = cand.get("verdicts") if isinstance(cand.get("verdicts"), Mapping) else {}
            plugin_overall = str(verdicts.get("overall_verdict") or "").upper()
            # 1) Explicit chain sequence map (`chain_sequences` / `sequences_by_chain`)
            seq_map: dict[str, str] = {}
            raw_seq_map = cand.get("chain_sequences") or cand.get("sequences_by_chain")
            if isinstance(raw_seq_map, Mapping):
                for k, v in raw_seq_map.items():
                    if isinstance(v, str) and v.strip():
                        seq_map[str(k).strip()] = v.strip().upper()

            # 2) Legacy MPNN@1 slash-delimited sequence (`seqA/seqB`) parsing
            raw_seq = str(cand.get("sequence") or "").strip().upper()
            if "/" in raw_seq and target_intent["locked_receptors"]:
                parts = [p.strip() for p in raw_seq.split("/") if p.strip()]
                # Match by declared chain order if lengths match; otherwise match by exact chain order or length
                mapped_from_slash: dict[str, str] = {}
                for chain_order in (declared_chain_order, sorted(declared_chain_order), ts_entity_order, sorted(target_intent["locked_receptors"])):
                    if chain_order and len(chain_order) == len(parts):
                        for ch_name, seg in zip(chain_order, parts):
                            mapped_from_slash.setdefault(ch_name, seg)
                        break
                if not mapped_from_slash:
                    # Fallback: align any slash segment whose length matches a locked receptor chain
                    used_parts: set[int] = set()
                    for rec_ch_id, ref_seq in sorted(target_intent["locked_receptors"].items()):
                        for pi, seg in enumerate(parts):
                            if pi not in used_parts and len(seg) == len(ref_seq):
                                mapped_from_slash[rec_ch_id] = seg
                                used_parts.add(pi)
                                break
                    # If still unmatched and locked receptor is chain A (first chain), check parts[0]
                    if not mapped_from_slash and parts:
                        first_rec = sorted(target_intent["locked_receptors"])[0]
                        mapped_from_slash[first_rec] = parts[0]
                for k, v in mapped_from_slash.items():
                    seq_map.setdefault(k, v)

            mut_count = 0
            mutated_chains: list[str] = []
            if target_intent["locked_receptors"] and seq_map:
                for rec_ch_id, ref_seq in target_intent["locked_receptors"].items():
                    obs_seq = seq_map.get(rec_ch_id)
                    if isinstance(obs_seq, str) and obs_seq:
                        diffs = sum(1 for a, b in zip(ref_seq, obs_seq) if a != b) + abs(len(ref_seq) - len(obs_seq))
                        if diffs > 0:
                            mut_count += diffs
                            mutated_chains.append(f"{rec_ch_id}:{diffs}/{len(ref_seq)}")

            s_sha = (
                (cand.get("structure") or {}).get("sha256")
                or (cand.get("evaluation_lineage") or {}).get("input_structure_sha256")
                or cohort_file_sha
                or hashlib.sha256(f"{job_id}:{member_id}".encode()).hexdigest()
            )
            seq_cand_lin = cand.get("evaluation_lineage") if isinstance(cand.get("evaluation_lineage"), Mapping) else {}
            seq_crit_sha = str(
                seq_cand_lin.get("evaluation_criteria_sha256")
                or cand.get("criteria_sha256")
                or layer1.get("evaluation_criteria_sha256")
                or ""
            ).strip()
            if mut_count > 0:
                total_receptor_mutations += mut_count
                for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                    eligibility_rows.append({
                        "member_id": member_id,
                        "structure_sha256": s_sha,
                        "criteria_sha256": seq_crit_sha,
                        "output_name": "candidate-cohort.json",
                        "downstream_purpose": purpose,
                        "eligibility_status": "INELIGIBLE_CONTRADICTED",
                        "reason": f"locked_receptor_mutated({mut_count}; {', '.join(mutated_chains)})",
                    })
            elif plugin_overall in ("REJECTED", "CONTRADICTED", "INSUFFICIENT_EVIDENCE", "UNASSESSED"):
                status = (
                    "INELIGIBLE_CONTRADICTED" if plugin_overall == "CONTRADICTED"
                    else ("INELIGIBLE_REJECTED" if plugin_overall == "REJECTED" else "INELIGIBLE_UNASSESSED")
                )
                for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                    eligibility_rows.append({
                        "member_id": member_id,
                        "structure_sha256": s_sha,
                        "criteria_sha256": seq_crit_sha,
                        "output_name": "candidate-cohort.json",
                        "downstream_purpose": purpose,
                        "eligibility_status": status,
                        "reason": f"plugin_verdict={plugin_overall}",
                    })
            elif not schema_validation["valid"]:
                for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                    eligibility_rows.append({
                        "member_id": member_id,
                        "structure_sha256": s_sha,
                        "criteria_sha256": seq_crit_sha,
                        "output_name": "candidate-cohort.json",
                        "downstream_purpose": purpose,
                        "eligibility_status": "INELIGIBLE_UNASSESSED",
                        "reason": f"schema_validation_failed({'; '.join(schema_validation['errors'][:3])})",
                    })
            else:
                for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                    eligibility_rows.append({
                        "member_id": member_id,
                        "structure_sha256": s_sha,
                        "criteria_sha256": seq_crit_sha,
                        "output_name": "candidate-cohort.json",
                        "downstream_purpose": purpose,
                        "eligibility_status": "ELIGIBLE",
                        "reason": "verified_sequence_cohort_eligible",
                    })

    # Handle native empty cohort (`candidates == []`) explicitly so downstream converges to SKIPPED_UPSTREAM_EMPTY!
    if not struct_outputs and isinstance(cohort_doc, Mapping) and len(cand_list) == 0:
        cohort_file_sha = (
            staged_files["candidate-cohort.json"][1]
            if "candidate-cohort.json" in staged_files
            else hashlib.sha256(f"{job_id}:native_empty".encode()).hexdigest()
        )
        criteria_sha_bound = str(layer1.get("evaluation_criteria_sha256") or "")
        for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
            eligibility_rows.append({
                "member_id": "__NATIVE_EMPTY_COHORT__",
                "structure_sha256": cohort_file_sha,
                "criteria_sha256": criteria_sha_bound,
                "output_name": "candidate-cohort.json",
                "downstream_purpose": purpose,
                "eligibility_status": consumption_gate.NATIVE_EMPTY_STATUS,
                "reason": "native_empty_cohort_zero_candidates",
                "missing_dimensions": [],
                "verified_dimensions": [],
            })

    # Overall scientific verdict for the receipt
    gen_statuses = [
        r["eligibility_status"]
        for r in eligibility_rows
        if r["downstream_purpose"] == consumption_gate.PURPOSE_GENERAL
    ]
    if total_chiral_inversions > 0 or total_receptor_mutations > 0 or any(s == "INELIGIBLE_CONTRADICTED" for s in gen_statuses):
        if any(s == "ELIGIBLE" for s in gen_statuses):
            # Mixed cohort: healthy siblings exist alongside contradicted members
            overall_verdict = "VERIFIED"
        else:
            overall_verdict = "CONTRADICTED"
    elif gen_statuses and all(s == consumption_gate.NATIVE_EMPTY_STATUS for s in gen_statuses):
        overall_verdict = "NATIVE_EMPTY_COHORT"
    elif gen_statuses and all(s == "INELIGIBLE_REJECTED" for s in gen_statuses):
        overall_verdict = "REJECTED"
    elif gen_statuses and all(s == "BACKBONE_ONLY_ELIGIBLE" for s in gen_statuses):
        overall_verdict = "BACKBONE_ONLY_VERIFIED"
    elif gen_statuses and any(s == "ELIGIBLE" for s in gen_statuses):
        overall_verdict = "VERIFIED"
    elif gen_statuses and all(s == "INELIGIBLE_UNASSESSED" for s in gen_statuses):
        overall_verdict = "UNASSESSED"
    else:
        overall_verdict = "VERIFIED" if schema_validation["valid"] else "UNASSESSED"

    return {
        "schema": RECEIPT_SCHEMA,
        "job_id": job_id,
        "run_id": run_id,
        "capability": capability,
        "operator_version": sm.OPERATOR_VERSION,
        "published_outputs": [
            {"output_name": name, "sha256": sha}
            for name, (_, sha) in sorted(staged_files.items())
        ],
        "layer1_frozen_intent": layer1,
        "layer2_model_actual_read": layer2,
        "layer3_coordinate_recomputation": {
            "structure_count": len(struct_reports),
            "total_chiral_inversions": total_chiral_inversions,
            "total_receptor_mutations": total_receptor_mutations,
            "total_origin_unplaced_sidechain_atoms": total_origin_unplaced_sc,
            "total_cross_interface_severe_clashes": total_cross_clashes,
            "structures": struct_reports,
        },
        "schema_validation": schema_validation,
        "consumption_eligibility": eligibility_rows,
        "overall_scientific_verdict": overall_verdict,
    }
