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
from . import consumption_gate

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
            "hotspots": [],
            "chemistry": None,
            "declared_chiralities": None,
        }
    locked_receptors: dict[str, str] = {}
    for ent in target_spec.get("entities") or ():
        if not isinstance(ent, Mapping):
            continue
        role = str(ent.get("role") or "").lower()
        ch = str(ent.get("chain") or "").strip()
        seq = str(ent.get("sequence") or "").strip()
        if role in ("target", "receptor") and ch and seq:
            locked_receptors[ch] = seq
    hotspots = list(target_spec.get("hotspot_residues") or target_spec.get("hotspots") or ())
    dc = target_spec.get("design_constraints") if isinstance(target_spec.get("design_constraints"), Mapping) else {}
    endpoint_a = None
    endpoint_b = None
    if isinstance(dc, Mapping):
        ce = dc.get("closure_endpoints") if isinstance(dc.get("closure_endpoints"), Mapping) else {}
        endpoint_a = dc.get("endpoint_a") or ce.get("endpoint_a") or ce.get("a")
        endpoint_b = dc.get("endpoint_b") or ce.get("endpoint_b") or ce.get("b")
    return {
        "target_id": target_spec.get("target_id"),
        "locked_receptors": locked_receptors,
        "hotspots": hotspots,
        "chemistry": dc.get("chemistry") if isinstance(dc, Mapping) else None,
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
        }
    dims = criteria.get("dimensions") if isinstance(criteria.get("dimensions"), Mapping) else {}
    geom = dims.get("geometry") if isinstance(dims.get("geometry"), Mapping) else {}
    site = dims.get("site_contact") if isinstance(dims.get("site_contact"), Mapping) else {}
    pose = dims.get("pose_preservation") if isinstance(dims.get("pose_preservation"), Mapping) else {}
    cons = dims.get("inter_model_consensus") if isinstance(dims.get("inter_model_consensus"), Mapping) else {}
    br = geom.get("bond_range_angstrom")
    bond_range = (float(br[0]), float(br[1])) if isinstance(br, (list, tuple)) and len(br) == 2 else None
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
        "chemistry": geom.get("chemistry"),
    }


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

    layer1 = {
        "input_pins": {
            role: {"artifact_ref": pin.get("artifact_ref"), "sha256": pin.get("sha256")}
            for role, pin in sorted(input_pins.items())
        },
        "target_id": target_intent["target_id"],
        "locked_receptor_chains": sorted(target_intent["locked_receptors"].keys()),
        "hotspot_count": len(target_intent["hotspots"]),
        "chemistry": criteria_intent["chemistry"] or target_intent["chemistry"],
        "bond_range_angstrom": list(criteria_intent["bond_range_angstrom"]) if criteria_intent["bond_range_angstrom"] else None,
        "min_hotspot_hits": criteria_intent["min_hotspot_hits"],
        "reference_structure_sha256": ref_struct_sha,
    }

    # ── Schema Validation (Draft 2020-12) ───────────────────────────────────────
    schema_checks: list[dict[str, Any]] = []
    all_schema_errors: list[str] = []
    for name, doc in sorted(staged_docs.items()):
        res = validate_science_io_document(doc)
        if res["checked"]:
            schema_checks.append({"output_name": name, **res})
            if not res["valid"]:
                all_schema_errors.extend(f"{name}: {e}" for e in res["errors"])
    # Also validate JSON files in staged_files that declare a science_io schema
    for name, (fpath, _) in sorted(staged_files.items()):
        if name in staged_docs or not name.endswith(".json"):
            continue
        doc = _safe_load_json_file(fpath)
        if doc is not None:
            res = validate_science_io_document(doc)
            if res["checked"]:
                schema_checks.append({"output_name": name, **res})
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
    cohort_doc = staged_docs.get("candidate-cohort.json")
    if cohort_doc is None and "candidate-cohort.json" in staged_files:
        cohort_doc = _safe_load_json_file(staged_files["candidate-cohort.json"][0])

    # Build lookup of candidate verdicts/metadata by structure SHA & filename
    cand_by_sha: dict[str, dict[str, Any]] = {}
    cand_list: list[dict[str, Any]] = []
    if isinstance(cohort_doc, Mapping):
        for idx, c in enumerate(cohort_doc.get("candidates") or ()):
            if not isinstance(c, Mapping):
                continue
            cd = dict(c)
            cd.setdefault("_index", idx)
            cand_list.append(cd)
            s_obj = cd.get("structure") if isinstance(cd.get("structure"), Mapping) else {}
            s_sha = s_obj.get("sha256")
            if isinstance(s_sha, str) and len(s_sha) == 64:
                cand_by_sha[s_sha] = cd
            el = cd.get("evaluation_lineage") if isinstance(cd.get("evaluation_lineage"), Mapping) else {}
            for k in ("annotated_structure_sha256", "raw_structure_sha256", "conformer_structure_sha256"):
                v = el.get(k)
                if isinstance(v, str) and len(v) == 64 and v not in cand_by_sha:
                    cand_by_sha[v] = cd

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

    chemistry = str(layer1["chemistry"] or "head_to_tail_amide")
    bond_range = criteria_intent["bond_range_angstrom"]
    clash_cutoff = criteria_intent["clash_cutoff_angstrom"]
    contact_cutoff = criteria_intent["contact_cutoff_angstrom"]
    min_hs = criteria_intent["min_hotspot_hits"]
    chain_mapping = cohort_doc.get("chain_mapping") if isinstance(cohort_doc, Mapping) else None

    boltz_preflight = layer2.get("boltz_preflight") if isinstance(layer2.get("boltz_preflight"), Mapping) else None
    boltz_preflight_failed = bool(
        boltz_preflight is not None
        and (
            boltz_preflight.get("parse_graph_confirmed") is not True
            or boltz_preflight.get("parser_pin_matched") is False
            or boltz_preflight.get("same_sequence_entity_collision") is True
        )
    )

    for out_name, fpath, sha in struct_outputs:
        _SETTLE_VERIFICATION_STATS["coordinate_files_scanned"] += 1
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
                    "output_name": out_name,
                    "downstream_purpose": purpose,
                    "eligibility_status": "INELIGIBLE_UNASSESSED",
                    "reason": f"structure_parse_failed({exc})",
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
                    "output_name": out_name,
                    "downstream_purpose": purpose,
                    "eligibility_status": "INELIGIBLE_REJECTED",
                    "reason": "empty_structure_zero_atoms",
                })
            continue

        matched_cand = cand_by_sha.get(sha)
        if matched_cand is None and len(cand_list) == 1:
            matched_cand = cand_list[0]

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

        # Ligand chirality, closure, masking, clashes & hotspots
        chirality_rep = None
        closure_rep = None
        clash_rep = None
        lig_summary = None
        chiral_inv = 0
        proxy_subs = 0
        origin_sc = 0
        valid_bb_frac = None
        valid_sc_frac = None

        if lig_id and parsed.chain(lig_id) is not None:
            lig_ch = parsed.chain(lig_id)
            assert lig_ch is not None
            valid_bb_frac = lig_ch.valid_backbone_fraction
            valid_sc_frac = lig_ch.valid_sidechain_atom_fraction
            origin_sc = lig_ch.origin_unplaced_sidechain_atoms
            total_origin_unplaced_sc += origin_sc

            # Find reference ligand chain if reference structure is available
            ref_lig_ch = None
            if ref_struct_parsed is not None:
                _, ref_lig_id = _infer_ligand_and_receptor_chains(
                    ref_struct_parsed, locked_receptors=target_intent["locked_receptors"]
                )
                if ref_lig_id:
                    cand_ref = ref_struct_parsed.chain(ref_lig_id)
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

            cand_chem = (matched_cand.get("chemistry") if isinstance(matched_cand, Mapping) else None) or chemistry
            if isinstance(cand_chem, Mapping):
                cand_chem = cand_chem.get("kind") or cand_chem.get("chemistry") or chemistry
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
            require_conn_here = (str(cand_chem).lower() != "linear") and (not is_raw_backbone_gen)
            if isinstance(criteria_doc, Mapping):
                gdim = (criteria_doc.get("dimensions") or {}).get("geometry") or {}
                if isinstance(gdim, Mapping) and gdim.get("require_struct_conn") is not None:
                    require_conn_here = bool(gdim["require_struct_conn"])
            closure_rep = sm.check_specified_closure(
                parsed,
                lig_id,
                chemistry=str(cand_chem),
                endpoint_a=ep_a,
                endpoint_b=ep_b,
                bond_range_angstrom=bond_range,
                require_struct_conn=require_conn_here,
            )

            clash_rep = sm.check_clashes_and_hotspots(
                parsed,
                ligand_chain_id=lig_id,
                receptor_chain_id=rec_id,
                hotspots=target_intent["hotspots"],
                clash_cutoff_angstrom=clash_cutoff,
                hotspot_contact_cutoff_angstrom=contact_cutoff,
                min_hotspot_hits=min_hs,
            )
            total_cross_clashes += int(clash_rep["cross_interface_severe_clash_count"])
            lig_summary = {
                "chain_id": lig_id,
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
        criteria_sha_bound = str(layer1.get("evaluation_criteria_sha256") or "")
        closure_verdict = str((closure_rep or {}).get("verdict") or "").upper()
        closure_chem = str((closure_rep or {}).get("chemistry") or "").lower()
        closure_required = bool(closure_rep is not None and closure_chem not in ("", "linear"))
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
        if closure_rep is not None and closure_verdict == "PASS":
            verified_dims.append("closure")
        if not schema_validation["valid"]:
            missing_dims.append("schema_validation")
        if lig_id is None:
            missing_dims.append("ligand_chain_unresolved")
        if closure_unassessed:
            missing_dims.append("closure_endpoints")
        if lig_summary is not None and not lig_all_atom_ok:
            missing_dims.append("all_atom_sidechains")

        if chiral_inv > 0 or rec_mutations > 0 or proxy_subs > 0 or chem_proxy_fail or boltz_preflight_failed:
            reasons = []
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
                    f"boltz_parse_graph_unconfirmed(issues={(boltz_preflight or {}).get('issues')})"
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
        elif lig_id is None:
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
            if mut_count > 0:
                total_receptor_mutations += mut_count
                for purpose in (consumption_gate.PURPOSE_GENERAL, consumption_gate.PURPOSE_BACKBONE):
                    eligibility_rows.append({
                        "member_id": member_id,
                        "structure_sha256": s_sha,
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
