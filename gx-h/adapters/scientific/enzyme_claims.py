"""Data dependencies of the released enzyme review workers, by reported claim."""


MODEL_INPUT_ROLES = ("activity_a", "activity_b", "temperature_model")
ACTIVITY = "glycosidase_activity_review"
EPISTASIS = "enzyme_epistasis_review"
EPISTASIS_OBSERVATION_METRICS = ("n_observed_variants", "n_target_observed_variants")
REVIEW_SCHEMAS = {ACTIVITY: {f"gx.{ACTIVITY}/{version}" for version in (1, 2, 3)},
                  EPISTASIS: {f"gx.{EPISTASIS}/{version}" for version in (1, 2, 3, 4)}}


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
    if known_votes:
        claims["model_ranking"] = dependency(*(role for role, voted in models.values() if voted))
    for method, (role, _) in models.items():
        claims[prediction_claim(method)] = dependency(role)
    return {"version": "gx.epistasis.review-claims/2", "claim_dependencies": {name: claims for name in names}}


def science_contract(capability):
    if capability not in {f"glycosidase-activity-review@{v}" for v in (1, 2, 3, 4, 5)}:
        return {}
    # The stability comparison supplies the variant panel used to pair samples.
    # The stage-aware workers additionally consume the bound context and assay.
    conditions = ["review_context", "assay"] if capability.endswith(("@3", "@4", "@5")) else []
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
