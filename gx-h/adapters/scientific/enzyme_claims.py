"""Data dependencies of the released enzyme review workers, by reported claim."""


MODEL_INPUT_ROLES = ("activity_a", "activity_b", "temperature_model")
ACTIVITY = "glycosidase_activity_review"
EPISTASIS = "enzyme_epistasis_review"
EPISTASIS_OBSERVATION_METRICS = ("n_observed_variants", "n_target_observed_variants")
REVIEW_SCHEMAS = {ACTIVITY: {f"gx.{ACTIVITY}/{version}" for version in (1, 2, 3)},
                  EPISTASIS: {f"gx.{EPISTASIS}/{version}" for version in (1, 2, 3, 4)}}


def science_contract(capability):
    if capability == "enzyme-epistasis-review@4":
        return {"version": "gx.epistasis.review-claims/1", "claim_dependencies": {"report.json": {
            "observations": {"required_roles": ["panel", "measurements"],
                             "metrics": list(EPISTASIS_OBSERVATION_METRICS)},
        }}}
    if capability not in {f"glycosidase-activity-review@{v}" for v in (1, 2, 3, 4)}:
        return {}
    # The stability comparison supplies the variant panel used to pair samples.
    # The stage-aware workers additionally consume the bound context and assay.
    conditions = ["review_context", "assay"] if capability.endswith(("@3", "@4")) else []
    return {"version": "gx.glycosidase.review-claims/1",
            "metric_scopes": {"report.json": {"n_target_observed_variants": "/target_endpoint_evaluation/target_endpoint"}},
            "claim_dependencies": {"report.json": {
        "panel": {"required_roles": ["stability"], "metrics": ["n_variants"]},
        "model_ranking": {"required_roles": ["stability", *MODEL_INPUT_ROLES]},
        "observations": {"required_roles": ["stability", "measurements"], "metrics": ["n_observed_variants"]},
        "target_endpoint": {"required_roles": ["stability", "measurements"], "optional_roles": conditions},
        "paired_count": {"required_roles": ["stability", "measurements"], "optional_roles": conditions,
                         "metrics": ["n_target_observed_variants"],
                         "empty_population": {"source_claim": "observations",
                             "count_fields": ["n_cohorts", "n_stage_cohorts", "n_target_observed_variants"]}},
    }}}
