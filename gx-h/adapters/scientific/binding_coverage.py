"""Independent experimental dissociation-constant coverage for candidate/target scopes."""
import math

from gx_core.p0.scientific_units import convert_value

DIMENSION = "experimental_binding_kd"


def kd_metric(row):
    return row.get("dimension") == DIMENSION or row.get("metric_id", row.get("metric")) in (
        "kd_nm", "kd_um", "experimental_kd")


def scope(row):
    return (row.get("canonical_entity_key") or row.get("candidate"), row.get("target_spec_sha256"),
            row.get("criteria_sha256"))


def measured_rows(document, ref, sha):
    """Use an acquired cohort's own sample and target binding, with a pointer into the original."""
    if not str(document.get("schema", "")).startswith("gx.candidate_cohort/"):
        return
    for i, member in enumerate(document.get("candidates") or ()):
        if not isinstance(member, dict):
            continue
        role = member.get("eval_role", document.get("eval_role", "candidate_eval"))
        if role != "candidate_eval":
            continue
        name = member.get("sequence") or member.get("candidate_id")
        lineage = member.get("evaluation_lineage") or {}
        for j, score in enumerate(member.get("scores") or ()):
            if not isinstance(score, dict) or not kd_metric(score):
                continue
            value, unit = score.get("value"), score.get("unit")
            if (not name or type(value) not in (int, float) or not math.isfinite(value)
                    or value <= 0 or convert_value(value, unit, "M") is None):
                continue
            yield {"candidate": name, "canonical_entity_key": member.get("canonical_entity_key") or name,
                   "criteria_sha256": member.get("criteria_sha256") or lineage.get("evaluation_criteria_sha256")
                                     or (score.get("scope") or {}).get("criteria_sha256") or document.get("evaluation_criteria_sha256"),
                   "target_spec_sha256": lineage.get("target_spec_sha256") or (score.get("scope") or {}).get("target_spec_sha256")
                                       or document.get("target_spec_sha256"),
                   "chemistry": member.get("chemistry"), "dimension": DIMENSION, "metric_id": score.get("metric") or score.get("metric_id") or "experimental_kd",
                   "value": value, "unit": unit, "raw_display": f"{value:g} {unit}", "operator": None,
                   "threshold": None, "reference_pose_ref": None, "capability": score.get("capability") or "wet_lab_spr_or_itc",
                   "source_artifact_ref": ref, "source_sha256": sha, "source_pointer": f"/candidates/{i}/scores/{j}/value",
                   "origin_kind": "experimental_observation", "eval_role": role, "status": "OBSERVED_NO_THRESHOLD",
                   "affects_promotion": False}


def missing_rows(candidates, measurements):
    covered = {scope(r) for r in measurements if r["dimension"] == DIMENSION
               and r.get("eval_role") == "candidate_eval" and r.get("value") is not None
               and r.get("target_spec_sha256") and r.get("criteria_sha256")
               and not r.get("adjudication_exclusion") and not r.get("role_assessment")
               and r.get("status") not in ("UNASSESSED", "CONTRADICTED")}
    for candidate in candidates:
        key = scope(candidate)
        if key in covered:
            continue
        covered.add(key)
        yield {"candidate": candidate["candidate"], "canonical_entity_key": key[0], "target_spec_sha256": key[1],
               "criteria_sha256": key[2], "chemistry": candidate.get("chemistry"), "dimension": DIMENSION,
               "capability": "wet_lab_spr_or_itc", "metric_id": "experimental_kd", "value": None, "unit": "nM",
               "raw_display": "UNASSESSED", "operator": None, "threshold": None, "reference_pose_ref": None,
               "source_artifact_ref": None, "origin_kind": "experimental_observation", "eval_role": "candidate_eval",
               "status": "UNASSESSED", "affects_promotion": False,
               "note": "No eligible experimental dissociation constant for this candidate and target scope."}
