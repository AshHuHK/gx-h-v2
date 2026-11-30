"""Bind catalytic predictions and a joint comparison with an existing stability report."""
from .activity import validate_assay

METHODS = {
    "catapro-activity@2": "methods/catapro.json",
    "catpred-activity@2": "methods/catpred.json",
    "dltkcat-activity@2": "methods/dltkcat.json",
    "glycosidase-activity-review@2": "methods/review.json",
}
REVIEW = "glycosidase-activity-review@2"
REVIEW_ROLES = ("activity_a", "activity_b", "temperature_model", "stability", "measurements")


def roles(capability):
    return REVIEW_ROLES if capability == REVIEW else ("panel", "assay")


def validate(ctx, capability, inputs, parameters, *, producers):
    expected = roles(capability)
    if parameters or len(inputs) != len(expected) or len(set(inputs)) != len(expected):
        raise ValueError(f"Supply distinct attachments in order {expected} with empty parameters.")
    known = {role: ctx.read_json(ref) for role, ref in zip(expected, inputs) if ref not in producers}
    if capability != REVIEW:
        if "panel" in known and known["panel"].get("schema") != "gx.glycosidase_stability_panel/1":
            raise ValueError("Supply the existing unlabeled single-substitution panel first.")
        if "assay" in known:
            validate_assay(known["assay"])
            if "panel" in known and known["panel"]["parent_id"] != known["assay"]["parent_id"]:
                raise ValueError("The assay and panel refer to different parents.")
        return
    schemas = {
        "activity_a": "gx.glycosidase_activity_scores/1", "activity_b": "gx.glycosidase_activity_scores/1",
        "temperature_model": "gx.glycosidase_activity_scores/1", "stability": "gx.glycosidase_stability_comparison/1",
        "measurements": "gx.glycosidase_activity_measurements/1",
    }
    for role, data in known.items():
        if data.get("schema") != schemas[role]:
            raise ValueError(f"Expected {schemas[role]} at {role}.")
    methods = [known[k].get("method") for k in ("activity_a", "activity_b") if k in known]
    if len(set(methods)) != len(methods) or not set(methods) <= {"catapro-activity@2", "catpred-activity@2"}:
        raise ValueError("Expected one CataPro and one CatPred report.")
    if "temperature_model" in known and known["temperature_model"].get("method") != "dltkcat-activity@2":
        raise ValueError("Expected the DLTKcat temperature-conditioned report as the third input.")


def bind(ctx, capability, refs, parameters):
    validate(ctx, capability, refs, parameters, producers={})
    return dict(zip(roles(capability), refs)), {}


def register(ctx):
    for method, manifest in METHODS.items():
        ctx.capabilities.add_manifest(manifest)
        ctx.goal_methods.register(method, validate=validate, bind=bind)
