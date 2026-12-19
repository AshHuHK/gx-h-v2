"""Unified PyRosetta head-to-tail amide closure relaxation & sequence-threading bridge (`rosetta-macrocycle-bridge@3`).

Backed by PEP 660 `gx_bio_entity`, Gemmi, `org.gx.bio-verifier@2.0.0`, and declarative `parameter_specs`.
"""

METHOD = "rosetta-macrocycle-bridge@3"
REQUIRED_GOVERNED_ROLES = ("target_spec",)


def _parameters(parameters):
    """Domain invariants not expressible in flat scalar parameter_specs."""
    given = dict(parameters)
    if given["binder_chain"].startswith("-"):
        raise ValueError("binder_chain must be a string not starting with '-'")
    seq_ov = given["sequence_override"]
    if seq_ov.startswith("-"):
        raise ValueError("sequence_override must be an uppercase 1-letter sequence string or empty")
    given["sequence_override"] = seq_ov.strip().upper()
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3):
        raise ValueError("Supply [structure, target_spec] or [structure, target_spec, sequence_cohort]")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) == 2:
        return {"structure": refs[0], "target_spec": refs[1]}, clean
    if len(refs) == 3:
        return {"structure": refs[0], "target_spec": refs[1], "sequence_cohort": refs[2]}, clean
    raise ValueError("Supply 2 or 3 inputs: [structure, target_spec, sequence_cohort?]")


def project(content):
    if not isinstance(content, dict) or not str(content.get("schema", "")).startswith("gx.candidate_cohort/"):
        return content
    candidates = content.get("candidates", [])
    top = candidates[0] if candidates else None
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "denominators": content.get("denominators"),
        "candidate_ids": [c.get("candidate_id") for c in candidates],
        "top_candidate_closure": top.get("closure") if top else None,
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def register(ctx):
    ctx.capabilities.add_manifest("methods/rosetta-macrocycle-bridge.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
