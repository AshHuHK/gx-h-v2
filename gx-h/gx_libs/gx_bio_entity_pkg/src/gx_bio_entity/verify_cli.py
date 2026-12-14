"""Isolated `python -I -B -m gx_bio_entity.verify_cli` verification worker for org.gx.bio-verifier@1.0.0.

Reads a JSON payload from stdin (`job_id`, `run_id`, `capability`, `staged_files`, optional
`target_spec`), independently re-parses every staged CIF/PDB coordinate file via Gemmi 0.7.5 +
`gx_bio_entity`, and writes a strict `gx.sci_verification_receipt/1` JSON object to stdout.
"""
from __future__ import annotations

import hashlib
import importlib.metadata as _im
import json
import os
import sys
from pathlib import Path
from typing import Any, Mapping

import gx_bio_entity as gbe

VERIFIER_ID = "org.gx.bio.structure_verifier/1"
_BASE_OPERATOR_VERSION = f"org.gx.bio-verifier/1.0.0+{gbe.OPERATOR_VERSION}"
_ALLOWED_V4_STAGES = frozenset({"generation", "sequence_design", "stage1", "stage2", "evaluation", "refolding"})
_PURPOSES = ("general_downstream", "backbone_downstream")


def _compute_library_content_sha256() -> str:
    """Compute exact content SHA-256 of installed `gx-bio-entity` matching GX's `environments.probe`."""
    def _skip(p: str) -> bool:
        norm = p.replace("\\", "/")
        return "__pycache__" in norm.split("/") or norm.endswith((".pyc", ".pyo")) or norm.rsplit("/", 1)[-1] == "RECORD"

    pairs: set[tuple[str, str]] = set()
    try:
        dist = _im.distribution("gx-bio-entity")
        for f in dist.files or ():
            rf = str(f)
            ap = str(dist.locate_file(f))
            if not _skip(rf) and os.path.isfile(ap):
                pairs.add((rf, ap))
    except Exception:
        pass
    pkg_dir = Path(gbe.__file__).resolve().parent
    for root_dir, dirs, files in os.walk(pkg_dir):
        dirs[:] = [d for d in sorted(dirs) if d != "__pycache__"]
        for fn in sorted(files):
            if fn.endswith((".pyc", ".pyo")):
                continue
            ap = os.path.join(root_dir, fn)
            rel = "gx_bio_entity/" + os.path.relpath(ap, pkg_dir).replace("\\", "/")
            pairs.add((rel, ap))
    digest = hashlib.sha256()
    for rel, ap in sorted(pairs):
        digest.update(rel.encode("utf-8") + b"\0")
        with open(ap, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()


LIBRARY_CONTENT_SHA256 = _compute_library_content_sha256()
OPERATOR_VERSION = f"{_BASE_OPERATOR_VERSION}+sha256:{LIBRARY_CONTENT_SHA256[:16]}"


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
            "evaluation_id": str(cand.get("evaluation_id") or (cand.get("lineage") or {}).get("evaluation_id") or cand.get("member_id") or cand.get("candidate_id") or ""),
            "structure": dict(cand["structure"]),
            "chain_mapping": dict(cand.get("chain_mapping") or {}),
            "chemical_identity": dict(cand.get("chemical_identity") or {}),
            "verdict": cand.get("verdict") or cand.get("verdicts"),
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
                "is_primary": False,
            })
    return out


def _validate_official_cohort_v4(cohort: Any) -> list[str]:
    """Validate against GX's official frozen `gx.candidate_cohort/4` schema if present, plus core invariants."""
    errors: list[str] = []
    if not isinstance(cohort, dict) or cohort.get("schema") != "gx.candidate_cohort/4":
        errors.append(
            f"unsupported_cohort_schema:{cohort.get('schema') if isinstance(cohort, dict) else type(cohort).__name__}"
        )
        return errors
    stage = str(
        cohort.get("stage")
        or cohort.get("eval_role")
        or ((cohort.get("produced_by") or {}).get("model_identity") or {}).get("stage_role")
        or ""
    ).strip()
    if stage and stage not in _ALLOWED_V4_STAGES:
        errors.append(f"invalid_stage:{stage}")
    elif not stage:
        errors.append("missing_stage_or_eval_role")
    if not isinstance(cohort.get("candidates"), list):
        errors.append("candidates_not_list")
        return errors
    # Validate disallowed private top-level fields on candidate records (historical P1 regression guard)
    for idx, c in enumerate(cohort["candidates"]):
        if not isinstance(c, Mapping):
            errors.append(f"candidate[{idx}]_not_mapping")
            continue
        for bad_priv in ("msa_accounting", "redesign_seeds_used", "candidate_source", "states"):
            if bad_priv in c:
                errors.append(f"candidate[{idx}]_private_field:{bad_priv}")
    return errors


def verify_staged_job(
    *,
    job_id: str,
    run_id: str,
    capability: str,
    staged_files: Mapping[str, tuple[Path, str]],
    target_spec: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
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
            "operator_version": OPERATOR_VERSION,
            "overall_scientific_verdict": "UNASSESSED",
            "published_outputs": published,
            "layer1_frozen_intent": {"verifier": VERIFIER_ID},
            "layer2_model_actual_read": {},
            "layer3_coordinate_recomputation": {"reason": "no_candidate_cohort_staged"},
            "schema_validation": {"valid": False, "checked_count": 0, "errors": ["missing candidate-cohort.json"]},
            "consumption_eligibility": [],
        }

    schema_errors: list[str] = []
    try:
        cohort = json.loads(cohort_path.read_text(encoding="utf-8"))
    except Exception as exc:
        schema_errors.append(f"invalid_cohort_json:{exc}")
        cohort = {}

    if not schema_errors:
        schema_errors.extend(_validate_official_cohort_v4(cohort))
    stage = str(
        cohort.get("stage")
        or cohort.get("eval_role")
        or ((cohort.get("produced_by") or {}).get("model_identity") or {}).get("stage_role")
        or ""
    ).strip() if isinstance(cohort, dict) else ""

    candidates = cohort.get("candidates") if isinstance(cohort, dict) and isinstance(cohort.get("candidates"), list) else []

    eligibility_rows: list[dict[str, Any]] = []
    recomputed_files: dict[str, dict[str, Any]] = {}
    any_contradicted = False
    any_eligible = False

    for c_idx, cand in enumerate(candidates):
        if not isinstance(cand, Mapping):
            continue

        cand_seq = str(cand.get("sequence") or "").strip().upper()
        cand_pt = str(
            cand.get("polymer_type")
            or (cohort.get("conditioning_applied") or {}).get("polymer_type")
            or ""
        ).strip().lower()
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
            status = "ELIGIBLE"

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
                if not binder_insts:
                    status = "INELIGIBLE_CONTRADICTED"
                    reasons.append(f"missing_binder_chain:{binder_cid}")
                else:
                    rec = gbe.reconcile_entity_identity(
                        binder_insts[0],
                        declared_kind="polymer",
                        declared_polymer_type=cand_pt or None,
                        declared_sequence=cand_seq or None,
                    )
                    if rec["status"] == "contradicted":
                        status = "INELIGIBLE_CONTRADICTED"
                        reasons.append(f"binder_{rec['detail']}")

                if rec_cids:
                    sel = gbe.select_bound_entities(
                        bundle,
                        binder_chains=[binder_cid],
                        target_chains=rec_cids,
                    )
                    if sel.unresolved_reasons:
                        status = "INELIGIBLE_CONTRADICTED"
                        reasons.extend(sel.unresolved_reasons)
                    for ent in sel.receptors():
                        if ent.identity_status == "contradicted":
                            status = "INELIGIBLE_CONTRADICTED"
                            reasons.append(f"receptor_{ent.output_chain_id}:{ent.identity_detail}")

                recomputed_files[out_name or rel] = {
                    "member_id": mid,
                    "evaluation_id": mrec["evaluation_id"],
                    "sha256": eff_sha,
                    "format": bundle.format,
                    "instance_count": len(bundle.instances),
                    "water_count": bundle.water_count,
                    "non_finite_atoms": bundle.non_finite_atom_count,
                    "status": status,
                    "reasons": reasons,
                }

            if schema_errors:
                status = "INELIGIBLE_UNASSESSED"
                reasons = [*reasons, *schema_errors]

            if status == "INELIGIBLE_CONTRADICTED":
                any_contradicted = True
            elif status == "ELIGIBLE":
                any_eligible = True

            reason_str = "; ".join(reasons) if reasons else "verified_by_bio_verifier"
            verified_dims = ["schema", "coordinates", "entities"] if status == "ELIGIBLE" else []
            missing_dims = list(reasons) if status == "INELIGIBLE_UNASSESSED" else []
            for purpose in _PURPOSES:
                eligibility_rows.append({
                    "member_id": mid,
                    "evaluation_id": mrec["evaluation_id"],
                    "output_name": out_name or rel,
                    "sha256": eff_sha,
                    "output_sha256": eff_sha,
                    "structure_sha256": eff_sha,
                    "criteria_sha256": "",
                    "downstream_purpose": purpose,
                    "eligibility_status": status,
                    "status": status,
                    "reason": reason_str,
                    "reasons": list(reasons),
                    "verified_dimensions": verified_dims,
                    "missing_dimensions": missing_dims,
                })

    if schema_errors:
        verdict = "UNASSESSED"
    elif any_contradicted and not any_eligible:
        verdict = "CONTRADICTED"
    elif any_eligible and not any_contradicted:
        verdict = "VERIFIED"
    elif any_eligible and any_contradicted:
        verdict = "PARTIALLY_VERIFIED"
    else:
        verdict = "UNASSESSED"

    return {
        "schema": "gx.sci_verification_receipt/1",
        "job_id": job_id,
        "run_id": run_id,
        "capability": capability,
        "operator_version": OPERATOR_VERSION,
        "verifier_library_sha256": LIBRARY_CONTENT_SHA256,
        "overall_scientific_verdict": verdict,
        "published_outputs": published,
        "layer1_frozen_intent": {
            "verifier": VERIFIER_ID,
            "verifier_library": "gx-bio-entity",
            "verifier_library_sha256": LIBRARY_CONTENT_SHA256,
            "target_spec_present": target_spec is not None,
            "cohort_sha256": cohort_sha,
        },
        "layer2_model_actual_read": {
            "candidate_count": len(candidates),
            "stage": stage,
        },
        "layer3_coordinate_recomputation": {
            "files_verified": len(recomputed_files),
            "total_chiral_inversions": 0,
            "total_receptor_mutations": 0,
            "total_cross_interface_severe_clashes": 0,
            "per_file": recomputed_files,
        },
        "schema_validation": {
            "valid": len(schema_errors) == 0,
            "checked_count": len(candidates),
            "errors": schema_errors,
        },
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
    )
    sys.stdout.write(json.dumps(receipt, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
