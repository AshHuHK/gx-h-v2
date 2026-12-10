"""Data dependencies of the released enzyme review workers, by reported claim."""

import json


MODEL_INPUT_ROLES = ("activity_a", "activity_b", "temperature_model")
ACTIVITY = "glycosidase_activity_review"
EPISTASIS = "enzyme_epistasis_review"
EPISTASIS_OBSERVATION_METRICS = ("n_observed_variants", "n_target_observed_variants")
REVIEW_SCHEMAS = {ACTIVITY: {f"gx.{ACTIVITY}/{version}" for version in (1, 2, 3)},
                  EPISTASIS: {f"gx.{EPISTASIS}/{version}" for version in (1, 2, 3, 4, 5)}}


# Each field below is a result of the signed worker. With a missing dependency its old
# value is withdrawn; the host does not recalculate the value from the remaining models.
EPISTASIS_SUMMARY_FIELDS = {
    "model_ranking": {"activity_kcat_beats_best_single_votes": None, "any_activity_kcat_negative_epistasis": None},
    "coupled_stability": {"coupled_stability_beats_best_single": None, "coupled_stability_epistasis_class": None},
    "adjudication": {"adjudication": "UNASSESSED", "synergistic_claim_blocked": None},
    "observations": {"experimental_target_stage_status": "UNASSESSED", "experimental_beats_best_single": None,
                     "experimental_epistasis_class": None, "experimental_target_condition_count": None,
                     "experimental_outcomes_by_condition": {}},
}


def prediction_claim(method):
    return "model_prediction:" + method


def overlap_claim(role, *, from_context=False):
    return "training_overlap:" + role + (":context" if from_context else "")


def overlap_from_context(report_schema, report_row, context_entry):
    """The released worker emits the status and evidence locators of its selected input."""
    if not isinstance(context_entry, dict) or context_entry.get("status") != report_row.get("status"):
        return False
    locators = context_entry.get("evidence_sources") or []
    # The /3 output protocol records only located audits. Earlier workers accepted an unlocated status.
    if report_schema == "gx.glycosidase_activity_review/3":
        locators = [s for s in locators if isinstance(s, str) and s.strip()] if isinstance(locators, list) else []
        if not locators:
            return False
    return locators == report_row.get("evidence_sources")


def bound_epistasis_contract(outputs, roles, read_input):
    """Interpret the released review's port/output protocol using the actual model documents."""
    required = {"panel", "measurements", "coupled_stability", *MODEL_INPUT_ROLES}
    names = [o["name"] for o in outputs if o["kind"] == "file:" + EPISTASIS and o.get("nature") == "analysis"
             and required <= set(o.get("source_roles", ()))]
    if not names or not required <= set(roles):
        return {}
    # The worker indexes the three bound activity inputs by the method in each score file.
    # Its vote combines only models which actually contributed a kcat endpoint.
    models = {}
    known_votes = True
    for role in MODEL_INPUT_ROLES:
        doc = read_input(role)
        if isinstance(doc, dict) and isinstance(doc.get("method"), str) and isinstance(doc.get("units"), dict):
            models[doc["method"]] = (role, "kcat" in doc["units"])
        else:
            known_votes = False

    def dependency(*inputs, metrics=()):
        return {"required_roles": ["panel", *inputs], **({"metrics": list(metrics)} if metrics else {})}

    claims = {"panel": dependency(metrics=["n_variants", "n_epistasis_quads"]),
              "observations": dependency("measurements", metrics=EPISTASIS_OBSERVATION_METRICS),
              "coupled_stability": dependency("coupled_stability"),
              "adjudication": dependency("coupled_stability", "measurements")}
    scoped = "assay" in roles and any("assay" in o.get("source_roles", ()) for o in outputs if o["name"] in names)
    if scoped:
        claims.update(
            observations=dependency("measurements", metrics=["n_observed_variants"]),
            target_endpoint=dependency("measurements", "assay"),
            paired_count={**dependency("measurements", "assay", metrics=["n_target_observed_variants"]),
                          "empty_population": {"source_claim": "observations",
                                               "count_fields": ["n_observed_variants", "n_target_observed_variants"]}},
            adjudication=dependency("coupled_stability", "measurements", "assay"),
        )
        for name in ("observations", "target_endpoint", "paired_count", "adjudication"):
            claims[name]["input_purposes"] = {"measurements": "REPORT_FORMAL_METRIC"}
    if known_votes:
        claims["model_ranking"] = dependency(*(role for role, voted in models.values() if voted))
    for method, (role, _) in models.items():
        claims[prediction_claim(method)] = dependency(role)
    return {"version": "gx.epistasis.review-claims/3" if scoped else "gx.epistasis.review-claims/2", "claim_dependencies": {name: claims for name in names}}


def science_contract(capability):
    if capability not in {f"glycosidase-activity-review@{v}" for v in (1, 2, 3, 4, 5, 6, 7)}:
        return {}
    # The stability comparison supplies the variant panel used to pair samples.
    # The stage-aware workers additionally consume the bound context and assay.
    conditions = [] if capability.endswith(("@1", "@2")) else ["review_context", "assay"]
    overlap = {overlap_claim(role, from_context=selected): {
                   "required_roles": [role, "review_context"] if selected else [role]}
               for role in MODEL_INPUT_ROLES for selected in (False, True)} if conditions else {}
    return {"version": "gx.glycosidase.review-claims/2" if conditions else "gx.glycosidase.review-claims/1",
            "metric_scopes": {"report.json": {"n_target_observed_variants": "/target_endpoint_evaluation/target_endpoint"}},
            "claim_dependencies": {"report.json": {
        "panel": {"required_roles": ["stability"], "metrics": ["n_variants"]},
        **overlap,
        "model_ranking": {"required_roles": ["stability", *MODEL_INPUT_ROLES]},
        "observations": {"required_roles": ["stability", "measurements"], "metrics": ["n_observed_variants"]},
        "target_endpoint": {"required_roles": ["stability", "measurements"], "optional_roles": conditions},
        "paired_count": {"required_roles": ["stability", "measurements"], "optional_roles": conditions,
                         "metrics": ["n_target_observed_variants"],
                         "empty_population": {"source_claim": "observations",
                             "count_fields": ["n_cohorts", "n_stage_cohorts", "n_target_observed_variants"]}},
    }}}


def cohort_populations(doc):
    """Project worker memberships when recorded, and retain aggregate-only historical groups."""
    target_eval = doc.get("target_endpoint_evaluation") or {}
    target = target_eval.get("target_endpoint") or {}
    # These fields identify the cohort as represented in the worker's match receipt.
    match_fields = ("endpoint", "unit", "conditions", "measurement_stage", "dimension",
                    "reference_key", "reference_value", "provenance")

    def match_key(record):
        return json.dumps([record.get(k) for k in match_fields], sort_keys=True)

    matches = {match_key(item) for item in target_eval.get("matched_cohorts", ())}
    groups = []
    for cohort in [*(doc.get("cohorts") or ()), *(doc.get("stage_cohorts") or ())]:
        if not isinstance(cohort, dict) or "n_paired" not in cohort or "endpoint" not in cohort:
            continue
        counts = {name: cohort[key] for name, key in (("absolute", "n_observed"), ("paired", "n_paired"),
                                                       ("log2_effect", "n_log2_effects")) if key in cohort}
        members = {}
        if isinstance(cohort.get("valid_observed_ids"), list):
            members["absolute"] = set(cohort["valid_observed_ids"])
        elif isinstance(variants := cohort.get("variants"), dict):
            excluded = set(cohort.get("invalid_observations") or ()) | set(cohort.get("below_loq_observations") or ())
            members["absolute"] = {key for key, val in variants.items() if val is not None and key not in excluded}
        if isinstance(ratios := cohort.get("observed_log2_ratio_to_wt"), dict):
            members["paired"] = set(ratios)
            members["log2_effect"] = {key for key, val in ratios.items() if val is not None}
        classification = cohort.get("stage_classification") or {}
        group = {k: cohort[k] for k in ("endpoint", "conditions", "measurement_stage", "source",
                                        "source_row_id", "selection", "residual_reference", "yield_reference") if k in cohort}
        group.update({k: classification[k] for k in ("measurement_stage", "reference_key", "reference_value")
                      if classification.get(k) is not None})
        if target and match_key({**cohort, **classification}) in matches:
            group["matched_target"] = {k: target[k] for k in ("endpoint", "conditions", "measurement_stage",
                                                              "reference_key", "reference_value") if k in target}
        group["counts"] = counts
        group["members"] = {name: sorted(keys) for name, keys in members.items()
                            if counts.get(name, len(keys)) == len(keys)}
        groups.append(group)
    group_by_scope = {}
    by_endpoint = {}
    for group in groups:
        endpoint = group["endpoint"]
        by_endpoint.setdefault(endpoint, []).append(group)
        # Only positive membership in this specific target's signed match receipt
        # joins differently named measurements. A shared dimension is insufficient.
        scope = (dict(group["matched_target"], scope_basis="WORKER_MATCHED_TARGET") if "matched_target" in group else
                 {k: group[k] for k in ("endpoint", "conditions", "measurement_stage", "reference_key", "reference_value",
                                         "residual_reference", "yield_reference") if k in group})
        key = json.dumps(scope, sort_keys=True)
        group_by_scope.setdefault(key, (scope, []))[1].append(group)

    def count(subset, name):
        if all(name in g["members"] or g["counts"].get(name) == 0 for g in subset):
            return len({v for g in subset for v in g["members"].get(name, ())})
        if len(subset) == 1:
            return subset[0]["counts"].get(name)
        return None

    totals = []
    for key in sorted(group_by_scope):
        scope, subset = group_by_scope[key]
        totals.append({**scope, "source_endpoints": sorted({g["endpoint"] for g in subset}),
                       "counts": {k: count(subset, k) for k in ("absolute", "paired", "log2_effect")}})
    return (sorted(groups, key=lambda g: json.dumps(g, sort_keys=True)), totals,
            {ep: count(group, "paired") for ep, group in by_endpoint.items()})
