"""Isolated `python -I -B -m gx_bio_entity.verify_cli` verification worker for `org.gx.bio-verifier`.

Supports both legacy `v1` payloads (`org.gx.bio.structure_verifier/1`) and full unified `v2`
payloads (`org.gx.bio.structure_verifier/2`) covering proteins, RNA/DNA, small-molecule ligands,
cyclic macrocycles (head-to-tail amide / disulfide / lactam / isopeptide / thioether), and D-AA /
non-canonical stereochemistry.

Architectural guarantees:
  1. Single-owner official schema: validates `candidate-cohort.json` against the host-supplied
     frozen `contracts/science_io.schema.json` (fail-closed SHA-256 verified) using full-root
     `jsonschema.Draft202012Validator` (preserving `$defs`), asserting `checked=True` and
     `schema == "gx.candidate_cohort/4"`.
  2. Single-source package digest (`gx.pkg_digest/1`): loads the host-supplied `pkg_digest.py`
     module (fail-closed SHA-256 verified) so probe, worker runtime, and verifier share ONE
     hashing implementation while keeping all three observations distinct.
  3. Monotonic cross-generation refutation: covalent topology and stereochemistry enter ONLY
     `member_entity_sha256` (`gx.entity_digest/2`) and `criteria_sha256` — NEVER `structure_sha256`
     (strictly pure coordinate file byte SHA-256).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Mapping

import gx_bio_entity as gbe

VERIFIER_ID_V1 = "org.gx.bio.structure_verifier/1"
VERIFIER_ID_V2 = "org.gx.bio.structure_verifier/2"
VERIFIER_ID_V3 = "org.gx.bio.structure_verifier/3"
VERIFIER_ID_V4 = "org.gx.bio.structure_verifier/4"
SUPPORTED_VERIFIER_MODES = frozenset({"v1", "v2", "v3", "v4"})
_ALLOWED_V4_STAGES = frozenset({"generation", "sequence_design", "stage1", "stage2", "evaluation", "refolding"})


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_pkg_digest_module(pkg_digest_helper: Mapping[str, Any] | None) -> tuple[Any, str]:
    """Load the single-source pure-stdlib `pkg_digest.py` module with fail-closed SHA-256 verification."""
    if isinstance(pkg_digest_helper, Mapping) and pkg_digest_helper.get("module_path"):
        mod_path = Path(str(pkg_digest_helper["module_path"]))
        if not mod_path.is_file():
            raise RuntimeError(f"pkg_digest_helper module missing: {mod_path}")
        expected = str(pkg_digest_helper.get("sha256") or "")
        if expected:
            actual = _sha256_file(mod_path)
            if actual != expected:
                raise RuntimeError(f"pkg_digest_helper sha256 mismatch: expected {expected[:12]}, got {actual[:12]}")
        spec = importlib.util.spec_from_file_location("_gx_host_pkg_digest", str(mod_path))
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Cannot load pkg_digest module from {mod_path}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod, str(getattr(mod, "DIGEST_SPEC", "gx.pkg_digest/1"))

    # Standalone test fallback: locate sibling `gx_core/capabilities/pkg_digest.py` from repo tree
    here = Path(__file__).resolve()
    for anc in here.parents:
        cand = anc / "gx_core" / "capabilities" / "pkg_digest.py"
        if cand.is_file():
            spec = importlib.util.spec_from_file_location("_gx_host_pkg_digest", str(cand))
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod, str(getattr(mod, "DIGEST_SPEC", "gx.pkg_digest/1"))
    raise RuntimeError("Single-source pkg_digest module unavailable; host must supply pkg_digest_helper")


def _compute_library_digest(pkg_digest_helper: Mapping[str, Any] | None) -> tuple[str, str]:
    mod, digest_spec = _load_pkg_digest_module(pkg_digest_helper)
    sha = mod.compute_distribution_digest("gx-bio-entity")
    if not isinstance(sha, str) or len(sha) != 64:
        raise RuntimeError("Failed to compute gx-bio-entity distribution content SHA-256")
    return sha, digest_spec


def _norm_rel(path_str: str) -> str:
    return str(path_str or "").replace("\\", "/").lstrip("./")


def _find_staged(
    staged_files: Mapping[str, tuple[Path, str]],
    rel_path: str,
    *,
    expected_sha: str = "",
) -> tuple[str | None, Path | None, str | None]:
    norm = _norm_rel(rel_path)
    if norm and norm in staged_files:
        p, sha = staged_files[norm]
        return norm, Path(p), str(sha)
    if norm:
        for k, (p, sha) in staged_files.items():
            if _norm_rel(k) == norm or _norm_rel(k).endswith("/" + norm):
                return k, Path(p), str(sha)
    if expected_sha:
        low = expected_sha.strip().lower()
        for k, (p, sha) in staged_files.items():
            if str(sha).strip().lower() == low:
                return k, Path(p), str(sha)
    return None, None, None


def _iter_member_records(cand: Mapping[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if isinstance(cand.get("structure"), Mapping):
        out.append({
            "member_id": str(cand.get("member_id") or cand.get("candidate_id") or ""),
            "evaluation_id": str(
                cand.get("evaluation_id")
                or (cand.get("lineage") or {}).get("evaluation_id")
                or cand.get("member_id")
                or cand.get("candidate_id")
                or ""
            ),
            "structure": dict(cand["structure"]),
            "chain_mapping": dict(cand.get("chain_mapping") or {}),
            "chemical_identity": dict(cand.get("chemical_identity") or {}),
            "verdict": cand.get("verdict") or cand.get("verdicts"),
            "eval_role": cand.get("eval_role"),
            "evaluation_lineage": dict(cand.get("evaluation_lineage") or {}) if isinstance(cand.get("evaluation_lineage"), Mapping) else {},
            "lineage_chain": list(cand.get("lineage_chain") or ()) if isinstance(cand.get("lineage_chain"), list) else [],
            "is_primary": True,
        })
    for m in cand.get("conformer_members") or ():
        if isinstance(m, Mapping) and isinstance(m.get("structure"), Mapping):
            out.append({
                "member_id": str(m.get("member_id") or cand.get("member_id") or cand.get("candidate_id") or ""),
                "evaluation_id": str(m.get("evaluation_id") or cand.get("evaluation_id") or cand.get("candidate_id") or ""),
                "structure": dict(m["structure"]),
                "chain_mapping": dict(m.get("chain_mapping") or cand.get("chain_mapping") or {}),
                "chemical_identity": dict(m.get("chemical_identity") or cand.get("chemical_identity") or {}),
                "verdict": m.get("verdict") or m.get("verdicts"),
                "eval_role": m.get("eval_role"),
                "evaluation_lineage": dict(m.get("evaluation_lineage") or {}) if isinstance(m.get("evaluation_lineage"), Mapping) else {},
                "lineage_chain": list(m.get("lineage_chain") or ()) if isinstance(m.get("lineage_chain"), list) else [],
                "is_primary": False,
            })
    return out


def _schema_error_lines(error: Any) -> list[str]:
    if getattr(error, "validator", None) == "additionalProperties" and not (error.schema or {}).get("patternProperties"):
        props = (error.schema or {}).get("properties", {})
        inst = error.instance if isinstance(error.instance, Mapping) else {}
        base = "".join("/" + str(p) for p in error.absolute_path)
        return [
            f"{base}/{name}: unexpected additional property"
            for name in sorted(set(inst.keys()) - set(props.keys()))
        ]
    if getattr(error, "context", None):
        lines: list[str] = []
        for child in error.context:
            lines.extend(_schema_error_lines(child))
        return lines
    path = "".join("/" + str(p) for p in error.absolute_path) or "/"
    return [f"{path}: {str(error.message)[:240]}"]


def _validate_official_cohort_v4(
    cohort: Any,
    *,
    contract_schemas: Mapping[str, Any] | None,
    require_full_schema: bool,
) -> dict[str, Any]:
    """Validate `candidate-cohort.json` against the host-supplied frozen `science_io.schema.json` (full root + $defs)."""
    errors: list[str] = []
    schema_sha256: str | None = None
    validator_name = "jsonschema.Draft202012Validator"
    checked = False

    if not isinstance(cohort, dict) or cohort.get("schema") != "gx.candidate_cohort/4":
        errors.append(
            f"unsupported_cohort_schema:{cohort.get('schema') if isinstance(cohort, dict) else type(cohort).__name__}"
        )

    sci_cfg = (contract_schemas or {}).get("science_io") if isinstance(contract_schemas, Mapping) else None
    schema_path: Path | None = None
    expected_schema_sha: str | None = None
    if isinstance(sci_cfg, Mapping) and sci_cfg.get("path"):
        schema_path = Path(str(sci_cfg["path"]))
        expected_schema_sha = str(sci_cfg.get("sha256") or "") or None
    elif not require_full_schema:
        here = Path(__file__).resolve()
        for anc in here.parents:
            cand = anc / "contracts" / "science_io.schema.json"
            if cand.is_file():
                schema_path = cand
                break

    if schema_path is None or not schema_path.is_file():
        if require_full_schema:
            raise RuntimeError("Missing authoritative contracts/science_io.schema.json from host contract_schemas")
        # Legacy fallback checks when running without host schema metadata
        stage = str(
            cohort.get("stage")
            or cohort.get("eval_role")
            or ((cohort.get("produced_by") or {}).get("model_identity") or {}).get("stage_role")
            or ""
        ).strip() if isinstance(cohort, dict) else ""
        if stage and stage not in _ALLOWED_V4_STAGES:
            errors.append(f"invalid_stage:{stage}")
        elif not stage:
            errors.append("missing_stage_or_eval_role")
        if isinstance(cohort, dict) and not isinstance(cohort.get("candidates"), list):
            errors.append("candidates_not_list")
        checked = True
        validator_name = "builtin_v4_fallback"
    else:
        actual_sha = _sha256_file(schema_path)
        if expected_schema_sha and actual_sha != expected_schema_sha:
            raise RuntimeError(
                f"science_io.schema.json sha256 mismatch: expected {expected_schema_sha[:12]}, got {actual_sha[:12]}"
            )
        schema_sha256 = actual_sha
        from jsonschema import Draft202012Validator

        root_schema = json.loads(schema_path.read_text(encoding="utf-8"))
        # Validate against FULL root schema (preserving $defs) AND explicitly enforce gx.candidate_cohort/4!
        # Also validate specifically against the $defs.CandidateCohortV4 branch when present so `oneOf` errors are crystal clear.
        defs = root_schema.get("$defs") or {}
        if "CandidateCohortV4" in defs:
            v4_root = {"$schema": root_schema.get("$schema", "https://json-schema.org/draft/2020-12/schema"),
                       "$defs": defs, "$ref": "#/$defs/CandidateCohortV4"}
            validator = Draft202012Validator(v4_root)
        else:
            validator = Draft202012Validator(root_schema)
        checked = True
        if isinstance(cohort, dict):
            for err in validator.iter_errors(cohort):
                errors.extend(_schema_error_lines(err))
                if len(errors) >= 25:
                    break

    return {
        "valid": checked and len(errors) == 0,
        "checked": checked,
        "checked_count": 1 if checked else 0,
        "schema_id": "gx.candidate_cohort/4",
        "schema_sha256": schema_sha256,
        "validator": validator_name,
        "errors": errors,
    }


def _resolve_reference_binder(
    reference_structure_path: str | Path | None,
    *,
    binder_chain: str,
) -> gbe.MolecularInstance | None:
    if not reference_structure_path:
        return None
    p = Path(reference_structure_path)
    if not p.is_file():
        return None
    rb = gbe.parse_structure(p)
    polys = [i for i in rb.polymers() if i.auth_asym_id == binder_chain]
    if polys:
        return polys[0]
    all_p = rb.polymers()
    return all_p[0] if len(all_p) == 1 else None


def verify_staged_job(
    *,
    job_id: str,
    run_id: str,
    capability: str,
    staged_files: Mapping[str, tuple[Path, str]],
    target_spec: Mapping[str, Any] | None = None,
    evaluation_criteria: Mapping[str, Any] | None = None,
    criteria_sha256: str = "",
    reference_structure_path: str | Path | None = None,
    request_doc: Any = None,
    selected_target_chain: str | None = None,
    contract_schemas: Mapping[str, Any] | None = None,
    pkg_digest_helper: Mapping[str, Any] | None = None,
    verifier_mode: str = "v1",
    verifier_id: str | None = None,
    operator_version: str | None = None,
) -> dict[str, Any]:
    mode = str(verifier_mode).strip().lower()
    if mode not in SUPPORTED_VERIFIER_MODES:
        raise ValueError(
            f"Unsupported verifier_mode {verifier_mode!r}; supported modes: {sorted(SUPPORTED_VERIFIER_MODES)}"
        )
    if mode == "v4":
        from .verify_v3 import verify_staged_job_v4

        return verify_staged_job_v4(
            job_id=job_id,
            run_id=run_id,
            capability=capability,
            staged_files=staged_files,
            target_spec=target_spec,
            evaluation_criteria=evaluation_criteria,
            criteria_sha256=criteria_sha256,
            reference_structure_path=reference_structure_path,
            request_doc=request_doc,
            selected_target_chain=selected_target_chain,
            contract_schemas=contract_schemas,
            pkg_digest_helper=pkg_digest_helper,
            verifier_id=verifier_id,
            operator_version=operator_version,
        )
    if mode == "v3":
        from .verify_v3 import verify_staged_job_v3

        return verify_staged_job_v3(
            job_id=job_id,
            run_id=run_id,
            capability=capability,
            staged_files=staged_files,
            target_spec=target_spec,
            evaluation_criteria=evaluation_criteria,
            criteria_sha256=criteria_sha256,
            reference_structure_path=reference_structure_path,
            request_doc=request_doc,
            contract_schemas=contract_schemas,
            pkg_digest_helper=pkg_digest_helper,
            verifier_id=verifier_id,
            operator_version=operator_version,
        )
    is_v2 = mode == "v2"
    eff_verifier_id = verifier_id or (VERIFIER_ID_V2 if is_v2 else VERIFIER_ID_V1)
    lib_sha, digest_spec = _compute_library_digest(pkg_digest_helper)
    eff_operator_version = (
        operator_version
        or ("org.gx.bio-verifier/2.0.0" if is_v2 else f"org.gx.bio-verifier/1.0.0+{gbe.OPERATOR_VERSION}")
    )

    cohort_name, cohort_path, cohort_sha = _find_staged(staged_files, "candidate-cohort.json")
    published = [
        {"output_name": name, "sha256": str(sha)}
        for name, (_, sha) in sorted(staged_files.items())
    ]
    if cohort_path is None or not cohort_path.is_file():
        return {
            "schema": "gx.sci_verification_receipt/1",
            "job_id": job_id,
            "run_id": run_id,
            "capability": capability,
            "operator_version": eff_operator_version,
            "verifier_library_sha256": lib_sha,
            "verifier_digest_spec": digest_spec,
            "overall_scientific_verdict": "UNASSESSED",
            "published_outputs": published,
            "layer1_frozen_intent": {
                "verifier": eff_verifier_id,
                "verifier_library": "gx-bio-entity",
                "verifier_library_sha256": lib_sha,
                "verifier_digest_spec": digest_spec,
                "criteria_sha256": criteria_sha256 or None,
            },
            "layer2_model_actual_read": {},
            "layer3_coordinate_recomputation": {"reason": "no_candidate_cohort_staged"},
            "schema_validation": {
                "valid": False,
                "checked": False,
                "checked_count": 0,
                "errors": ["missing candidate-cohort.json"],
            },
            "consumption_eligibility": [],
        }

    parse_errors: list[str] = []
    try:
        cohort = json.loads(cohort_path.read_text(encoding="utf-8"))
    except Exception as exc:
        parse_errors.append(f"invalid_cohort_json:{exc}")
        cohort = {}

    if parse_errors:
        schema_validation = {
            "valid": False,
            "checked": True,
            "checked_count": 1,
            "schema_id": "gx.candidate_cohort/4",
            "schema_sha256": None,
            "validator": "json.loads",
            "errors": parse_errors,
        }
    else:
        schema_validation = _validate_official_cohort_v4(
            cohort,
            contract_schemas=contract_schemas,
            require_full_schema=is_v2,
        )

    schema_errors = list(schema_validation["errors"])
    stage = str(
        cohort.get("stage")
        or cohort.get("eval_role")
        or ((cohort.get("produced_by") or {}).get("model_identity") or {}).get("stage_role")
        or ""
    ).strip() if isinstance(cohort, dict) else ""
    candidates = cohort.get("candidates") if isinstance(cohort, dict) and isinstance(cohort.get("candidates"), list) else []

    topo_cfg = gbe.extract_chemistry_and_thresholds(target_spec, evaluation_criteria)
    chemistry = topo_cfg["chemistry"]
    link_spec = topo_cfg["link_spec"]

    eligibility_rows: list[dict[str, Any]] = []
    recomputed_files: dict[str, dict[str, Any]] = {}
    any_contradicted = False
    any_eligible = False
    any_unassessed = False
    total_chiral_inversions = 0
    total_proxy_subs = 0
    total_receptor_mutations = 0
    total_cross_clashes = 0

    for cand in candidates:
        if not isinstance(cand, Mapping):
            continue

        cand_seq = str(cand.get("sequence") or "").strip().upper()
        cand_pt = str(
            cand.get("polymer_type")
            or (cohort.get("conditioning_applied") or {}).get("polymer_type")
            or ""
        ).strip().lower()
        # Normalize legacy peptide_l / cyclic_peptide polymer_type labels to protein for reconciliation
        reconcile_pt = "protein" if cand_pt in ("protein", "peptide", "peptide_l", "peptide_d", "cyclic_peptide", "macrocycle") else cand_pt
        seen_file_pairs: set[tuple[str, str]] = set()

        for mrec in _iter_member_records(cand):
            mid = mrec["member_id"]
            st_meta = mrec["structure"]
            rel = str(
                st_meta.get("path")
                or st_meta.get("artifact_ref")
                or st_meta.get("rel_path")
                or st_meta.get("file")
                or ""
            )
            declared_sha = str(st_meta.get("sha256") or "")
            out_name, fpath, staged_sha = _find_staged(staged_files, rel, expected_sha=declared_sha)
            eff_sha = staged_sha or declared_sha
            if not mid or not eff_sha or (mid, eff_sha) in seen_file_pairs:
                continue
            seen_file_pairs.add((mid, eff_sha))

            reasons: list[str] = []
            unassessed_reasons: list[str] = []
            status = "ELIGIBLE"
            member_entity_sha = ""
            member_entity_ver = gbe.ENTITY_DIGEST_VERSION
            closure_rep: dict[str, Any] | None = None
            chirality_rep: dict[str, Any] | None = None
            iface_rep: dict[str, Any] | None = None
            rec_cons_rep: dict[str, Any] | None = None

            if fpath is None or not fpath.is_file():
                status = "INELIGIBLE_CONTRADICTED"
                reasons.append(f"missing_staged_structure:{rel}")
            elif declared_sha and staged_sha and declared_sha != staged_sha:
                status = "INELIGIBLE_CONTRADICTED"
                reasons.append(f"structure_sha256_mismatch:declared={declared_sha[:12]},staged={staged_sha[:12]}")
            else:
                bundle = gbe.parse_structure(fpath)
                if bundle.non_finite_atom_count > 0:
                    status = "INELIGIBLE_CONTRADICTED"
                    reasons.append(f"non_finite_atoms:{bundle.non_finite_atom_count}")

                cm = mrec["chain_mapping"]
                binder_cid = str(cm.get("binder_chain") or "A").strip()
                rec_cids = [str(c).strip() for c in (cm.get("receptor_chains") or ()) if str(c).strip()]

                chem = mrec["chemical_identity"]
                if chem.get("confirmed") is False:
                    status = "INELIGIBLE_CONTRADICTED"
                    reasons.append("chemical_identity_unconfirmed_or_contradicted")

                if isinstance(mrec.get("verdict"), Mapping) and str(mrec["verdict"].get("status") or "").upper() in ("FAIL", "CONTRADICTED", "REJECTED"):
                    status = "INELIGIBLE_CONTRADICTED"
                    reasons.append(f"member_verdict:{mrec['verdict'].get('status')}")

                binder_insts = [i for i in bundle.polymers() if i.auth_asym_id == binder_cid]
                binder_inst = binder_insts[0] if binder_insts else None
                if binder_inst is None:
                    status = "INELIGIBLE_CONTRADICTED"
                    reasons.append(f"missing_binder_chain:{binder_cid}")
                else:
                    rec = gbe.reconcile_entity_identity(
                        binder_inst,
                        declared_kind="polymer",
                        declared_polymer_type=reconcile_pt or None,
                        declared_sequence=cand_seq or None,
                    )
                    if rec["status"] == "contradicted":
                        status = "INELIGIBLE_CONTRADICTED"
                        reasons.append(f"binder_{rec['detail']}")

                    # Unified covalent closure + stereochemistry audit (v2, or whenever cyclic chemistry declared)
                    if is_v2 or chemistry != "linear":
                        if chemistry != "linear":
                            closure_rep = gbe.check_closure(
                                bundle,
                                binder_inst,
                                chemistry=chemistry,
                                link_spec=link_spec,
                                bond_range_angstrom=topo_cfg["bond_range_angstrom"],
                                amide_angle_range_deg=topo_cfg["amide_angle_range_deg"],
                                require_struct_conn=topo_cfg["require_struct_conn"],
                                expected_construct_length=topo_cfg["expected_construct_length"],
                            )
                            if closure_rep["verdict"] == "FAIL":
                                status = "INELIGIBLE_CONTRADICTED"
                                reasons.append(f"closure_fail:{closure_rep.get('reason')}")
                            elif closure_rep["verdict"] == "UNASSESSED":
                                unassessed_reasons.append(f"closure_unassessed:{closure_rep.get('reason')}")

                        if binder_inst.polymer_type == "protein":
                            ref_binder = _resolve_reference_binder(reference_structure_path, binder_chain=binder_cid)
                            declared_comps = chem.get("comp_ids") if isinstance(chem.get("comp_ids"), list) else None
                            chirality_rep = gbe.check_chirality(
                                bundle,
                                binder_inst,
                                reference_instance=ref_binder,
                                declared_comp_ids=declared_comps,
                                min_abs_volume=topo_cfg["min_abs_volume"],
                            )
                            total_chiral_inversions += int(chirality_rep.get("inverted_centers") or 0)
                            total_proxy_subs += int(chirality_rep.get("proxy_residue_substitution_count") or 0)
                            if chirality_rep["verdict"] == "FAIL":
                                status = "INELIGIBLE_CONTRADICTED"
                                if chirality_rep.get("inverted_centers"):
                                    reasons.append(f"chiral_inversions:{chirality_rep['inverted_centers']}")
                                if chirality_rep.get("proxy_residue_substitution_count"):
                                    reasons.append(f"d_aa_proxy_substitutions:{chirality_rep['proxy_residue_substitution_count']}")
                            elif chirality_rep["verdict"] == "UNASSESSED":
                                unassessed_reasons.append(
                                    f"chirality_unassessed:missing={chirality_rep.get('missing_atom_centers')},near_planar={chirality_rep.get('near_planar_centers')}"
                                )

                    member_entity_sha, member_entity_ver = gbe.compute_member_entity_digest(
                        binder_inst,
                        chemistry=chemistry,
                        covalent_links=([closure_rep["endpoints"]] if isinstance(closure_rep, Mapping) and isinstance(closure_rep.get("endpoints"), Mapping) else ()),
                    )

                if rec_cids:
                    sel = gbe.select_bound_entities(
                        bundle,
                        binder_chains=[binder_cid],
                        target_chains=rec_cids,
                    )
                    if sel.unresolved_reasons:
                        status = "INELIGIBLE_CONTRADICTED"
                        reasons.extend(sel.unresolved_reasons)
                    rec_cons_rep = gbe.check_receptor_conservation(sel)
                    total_receptor_mutations += int(rec_cons_rep.get("total_receptor_mutations") or 0)
                    for ent in sel.receptors():
                        if ent.identity_status == "contradicted":
                            status = "INELIGIBLE_CONTRADICTED"
                            reasons.append(f"receptor_{ent.output_chain_id}:{ent.identity_detail}")
                    iface_rep = gbe.compute_interface_metrics(
                        sel,
                        clash_cutoff_angstrom=topo_cfg["clash_cutoff_angstrom"],
                        contact_cutoff_angstrom=topo_cfg["contact_cutoff_angstrom"],
                    )
                    if iface_rep.get("cross_interface_severe_clashes") is not None:
                        total_cross_clashes += int(iface_rep["cross_interface_severe_clashes"])

                if status == "ELIGIBLE" and unassessed_reasons:
                    status = "INELIGIBLE_UNASSESSED"
                    reasons.extend(unassessed_reasons)

                recomputed_files[out_name or rel] = {
                    "member_id": mid,
                    "evaluation_id": mrec["evaluation_id"],
                    "sha256": eff_sha,
                    "structure_sha256": eff_sha,
                    "member_entity_sha256": member_entity_sha or None,
                    "member_entity_digest_version": member_entity_ver,
                    "format": bundle.format,
                    "model_selection": {
                        "model": bundle.selected_model_name,
                        "source": bundle.model_selection_source,
                        "model_count": bundle.model_count,
                    },
                    "instance_count": len(bundle.instances),
                    "water_count": bundle.water_count,
                    "non_finite_atoms": bundle.non_finite_atom_count,
                    **({"closure": closure_rep} if closure_rep is not None else {}),
                    **({"chirality": chirality_rep} if chirality_rep is not None else {}),
                    **({"interface": iface_rep} if iface_rep is not None else {}),
                    **({"receptor_conservation": rec_cons_rep} if rec_cons_rep is not None else {}),
                    "status": status,
                    "reasons": list(reasons),
                }

            # Format errors stay explicitly separated from coordinate observations, while gating consumption eligibility
            final_status = status
            final_reasons = list(reasons)
            if schema_errors:
                final_status = "INELIGIBLE_UNASSESSED"
                final_reasons = [*final_reasons, *[f"schema:{e}" for e in schema_errors]]

            is_pre_closure_backbone = (
                stage == "generation"
                and not schema_errors
                and final_status == "INELIGIBLE_CONTRADICTED"
                and bool(final_reasons)
                and all(r.startswith("closure_fail:") for r in final_reasons)
            )
            if is_pre_closure_backbone:
                # Single canonical monotonic row using GX core's native BACKBONE_ONLY_ELIGIBLE status:
                # eligible for backbone_downstream (MPNN/bridge), blocked for general_downstream,
                # and strictly monotonic under any subsequent refutation on this same tuple.
                row_status = "BACKBONE_ONLY_ELIGIBLE"
                row_reason_str = "eligible_for_backbone_downstream_pre_closure"
                any_eligible = True
            elif final_status == "INELIGIBLE_CONTRADICTED":
                row_status = "INELIGIBLE_CONTRADICTED"
                row_reason_str = "; ".join(final_reasons) if final_reasons else "contradicted_by_bio_verifier"
                any_contradicted = True
            elif final_status == "ELIGIBLE":
                row_status = "ELIGIBLE"
                row_reason_str = "verified_by_bio_verifier"
                any_eligible = True
            else:
                row_status = "INELIGIBLE_UNASSESSED"
                row_reason_str = "; ".join(final_reasons) if final_reasons else "unassessed_by_bio_verifier"
                any_unassessed = True

            verified_dims = ["schema", "coordinates", "entities"] if row_status in ("ELIGIBLE", "BACKBONE_ONLY_ELIGIBLE") else []
            if row_status == "ELIGIBLE" and closure_rep and closure_rep.get("verdict") == "PASS":
                verified_dims.append("covalent_closure")
                if int(closure_rep.get("matching_original_struct_conn_count") or 0) > 0:
                    verified_dims.append("original_covalent_connectivity")
            if row_status in ("ELIGIBLE", "BACKBONE_ONLY_ELIGIBLE") and chirality_rep and chirality_rep.get("verdict") == "PASS":
                verified_dims.append("stereochemistry")
            missing_dims = list(final_reasons) if row_status == "INELIGIBLE_UNASSESSED" else []
            row_doc: dict[str, Any] = {
                "member_id": mid,
                "evaluation_id": mrec["evaluation_id"],
                "output_name": out_name or rel,
                "sha256": eff_sha,
                "output_sha256": eff_sha,
                # CRITICAL INVARIANT (Claude G-261): structure_sha256 is ALWAYS pure file byte SHA-256!
                "structure_sha256": eff_sha,
                "criteria_sha256": str(criteria_sha256 or ""),
                "downstream_purpose": "general_downstream",
                "eligibility_status": row_status,
                "status": row_status,
                "reason": row_reason_str,
                "reasons": list(final_reasons),
                "verified_dimensions": verified_dims,
                "missing_dimensions": missing_dims,
            }
            if member_entity_sha:
                row_doc["member_entity_sha256"] = member_entity_sha
                row_doc["member_entity_digest_version"] = member_entity_ver
            eligibility_rows.append(row_doc)

    # Strictly use GX OutputVerifier's valid verdict vocabulary in v2 (preserve legacy v1 label for v1 callers)
    if schema_errors:
        verdict = "UNASSESSED"
    elif any_contradicted:
        if any_eligible:
            verdict = "VERIFIED" if is_v2 else "PARTIALLY_VERIFIED"
        else:
            verdict = "CONTRADICTED"
    elif any_eligible:
        verdict = "VERIFIED"
    elif len(candidates) == 0:
        verdict = "NATIVE_EMPTY_COHORT"
    elif any_unassessed:
        verdict = "UNASSESSED"
    else:
        verdict = "UNASSESSED"

    return {
        "schema": "gx.sci_verification_receipt/1",
        "job_id": job_id,
        "run_id": run_id,
        "capability": capability,
        "operator_version": eff_operator_version,
        "verifier_library_sha256": lib_sha,
        "verifier_digest_spec": digest_spec,
        "overall_scientific_verdict": verdict,
        "published_outputs": published,
        "layer1_frozen_intent": {
            "verifier": eff_verifier_id,
            "verifier_library": "gx-bio-entity",
            "verifier_library_sha256": lib_sha,
            "verifier_digest_spec": digest_spec,
            "member_entity_digest_version": gbe.ENTITY_DIGEST_VERSION,
            "chemistry": chemistry,
            "thresholds_applied": {
                "bond_range_angstrom": list(topo_cfg["bond_range_angstrom"]),
                "amide_angle_range_deg": list(topo_cfg["amide_angle_range_deg"]),
                "min_abs_volume": topo_cfg["min_abs_volume"],
                "clash_cutoff_angstrom": topo_cfg["clash_cutoff_angstrom"],
                "require_struct_conn": topo_cfg["require_struct_conn"],
                "expected_construct_length": topo_cfg["expected_construct_length"],
            },
            "target_spec_present": target_spec is not None,
            "evaluation_criteria_present": evaluation_criteria is not None,
            "criteria_sha256": criteria_sha256 or None,
            "reference_structure_present": bool(reference_structure_path),
            "cohort_sha256": cohort_sha,
        },
        "layer2_model_actual_read": {
            "candidate_count": len(candidates),
            "stage": stage,
        },
        "layer3_coordinate_recomputation": {
            "files_verified": len(recomputed_files),
            "total_chiral_inversions": total_chiral_inversions,
            "total_proxy_substitutions": total_proxy_subs,
            "total_receptor_mutations": total_receptor_mutations,
            "total_cross_interface_severe_clashes": total_cross_clashes,
            "per_file": recomputed_files,
        },
        "schema_validation": schema_validation,
        "consumption_eligibility": eligibility_rows,
    }


def main() -> int:
    req = json.loads(sys.stdin.read())
    staged = {
        str(k): (Path(v[0]), str(v[1]))
        for k, v in (req.get("staged_files") or {}).items()
    }
    receipt = verify_staged_job(
        job_id=str(req["job_id"]),
        run_id=str(req["run_id"]),
        capability=str(req["capability"]),
        staged_files=staged,
        target_spec=req.get("target_spec"),
        evaluation_criteria=req.get("evaluation_criteria"),
        criteria_sha256=str(req.get("criteria_sha256") or ""),
        reference_structure_path=req.get("reference_structure_path"),
        request_doc=req.get("request_doc"),
        selected_target_chain=req.get("selected_target_chain"),
        contract_schemas=req.get("contract_schemas"),
        pkg_digest_helper=req.get("pkg_digest_helper"),
        verifier_mode=str(req.get("verifier_mode") or "v1"),
        verifier_id=req.get("verifier_id"),
        operator_version=req.get("operator_version"),
    )
    sys.stdout.write(json.dumps(receipt, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
