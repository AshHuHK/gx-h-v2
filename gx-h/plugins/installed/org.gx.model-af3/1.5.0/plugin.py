"""Unified AlphaFold 3 Orthogonal Macrocycle Co-Folding Plugin (`af3-macrocycle-cofold-eval@4`)."""

METHOD = "af3-macrocycle-cofold-eval@4"
REQUIRED_GOVERNED_ROLES = ("target_spec", "evaluation_criteria")


def _parameters(parameters):
    """Domain invariants not expressible in flat scalar parameter_specs."""
    given = dict(parameters)
    bc = given["binder_chain"]
    if bc.startswith("-"):
        raise ValueError("binder_chain must be a string not starting with '-'")
    given["binder_chain"] = bc.strip()
    buckets = given["buckets"].strip()
    if not buckets or not all(p.strip().isdigit() for p in buckets.split(",")):
        raise ValueError("buckets must be a comma-separated list of positive integers")
    given["buckets"] = buckets
    if float(given["hotspot_contact_cutoff"]) <= 0.0:
        raise ValueError("hotspot_contact_cutoff must be a positive finite number")
    forb = float(given["forbidden_clearance_angstrom"])
    if forb != -1.0 and forb <= 0.0:
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or > 0")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3, 4):
        raise ValueError("Supply [structure, target_spec, evaluation_criteria?, target_msa_data?]")
    _parameters(parameters)


def _classify_optional_port(ctx, ref):
    if ctx is None:
        return None
    meta = ctx.describe(ref)
    kind = str(meta.get("kind") or "").removeprefix("file:").lower()
    rel = str(meta.get("rel_path") or "").lower()
    if kind in ("gx_evaluation_criteria", "evaluation_criteria") or "criteria" in rel:
        return "evaluation_criteria"
    if kind in ("af3_input_json", "msa_features", "target_msa", "a3m") or "msa" in rel:
        return "target_msa_data"
    if rel.endswith(".json"):
        try:
            doc = ctx.read_json(ref)
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            if str(doc.get("schema") or "").startswith("gx.evaluation_criteria/"):
                return "evaluation_criteria"
            if doc.get("dialect") == "alphafold3" or "sequences" in doc:
                return "target_msa_data"
    return None


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) < 2 or len(refs) > 4:
        raise ValueError("Supply 2, 3, or 4 inputs")
    ports = {"structure": refs[0], "target_spec": refs[1]}
    default_order = ("evaluation_criteria", "target_msa_data")
    for ref in refs[2:]:
        role = _classify_optional_port(ctx, ref)
        if role is None or role in ports:
            role = next(r for r in default_order if r not in ports)
        ports[role] = ref
    return ports, clean


def project(content):
    if not isinstance(content, dict) or content.get("schema") != "gx.candidate_cohort/4":
        return content
    cands = content.get("candidates") or []
    c0 = cands[0] if cands else {}
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "closure": c0.get("closure"),
        "verdicts": c0.get("verdicts"),
        "raw_measurements": c0.get("raw_measurements"),
        "scores": c0.get("scores", []),
        "read_full_cohort_with": "gx_read_artifact",
    }


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def register(ctx):
    ctx.capabilities.add_manifest("methods/af3-macrocycle-cofold-eval.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
