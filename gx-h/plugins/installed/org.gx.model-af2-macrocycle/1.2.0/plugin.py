"""Unified AlphaFold 2.3.2 cyclic-offset macrocycle refolding & evaluation plugin (`af2-macrocycle-cofold-eval@6`).

Backed by PEP 660 `gx_bio_entity`, Gemmi, `org.gx.bio-verifier@2.0.0`, and declarative `parameter_specs`.
"""

METHOD = "af2-macrocycle-cofold-eval@6"
REQUIRED_GOVERNED_ROLES = ("target_spec", "evaluation_criteria")
INSTALLED_AF2_COMPLEX_PTM_MODELS = 2


def _parameters(parameters):
    """Cross-parameter and domain invariants not expressible in flat scalar parameter_specs."""
    given = dict(parameters)
    for sname in ("binder_chain", "parent_member_id"):
        sval = given[sname]
        if sval.startswith("-"):
            raise ValueError(f"{sname} must be a string not starting with '-'")
        given[sname] = sval.strip()
    if given["weight_profile"] == "complex_ptm_template_holdout" and given["num_models"] > INSTALLED_AF2_COMPLEX_PTM_MODELS:
        raise ValueError(f"num_models must be in [1, {INSTALLED_AF2_COMPLEX_PTM_MODELS}] for weight_profile=complex_ptm_template_holdout")
    if float(given["hotspot_contact_cutoff"]) <= 0.0:
        raise ValueError("hotspot_contact_cutoff must be a positive finite number")
    forb = float(given["forbidden_clearance_angstrom"])
    if forb != -1.0 and forb <= 0.0:
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or > 0")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3, 4):
        raise ValueError(
            "Supply [structure, target_spec], [structure, target_spec, evaluation_criteria], "
            "or [structure, target_spec, evaluation_criteria, parent_cohort]"
        )
    _parameters(parameters)


def _classify_optional_port(ctx, ref):
    try:
        doc = ctx.json(ref)
        if isinstance(doc, dict):
            sch = str(doc.get("schema") or "")
            if sch.startswith("gx.candidate_cohort/"):
                return "parent_cohort"
            if sch.startswith("gx.evaluation_criteria/"):
                return "evaluation_criteria"
    except Exception:
        pass
    try:
        desc = ctx.describe(ref) or {}
        kind = str(desc.get("kind") or "")
        if "cohort" in kind:
            return "parent_cohort"
        if "criteria" in kind:
            return "evaluation_criteria"
    except Exception:
        pass
    return None


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) < 2 or len(refs) > 4:
        raise ValueError("Supply 2, 3, or 4 inputs")
    ports = {"structure": refs[0], "target_spec": refs[1]}
    default_order = ("evaluation_criteria", "parent_cohort")
    for ref in refs[2:]:
        role = _classify_optional_port(ctx, ref)
        if role is None or role in ports:
            role = next(r for r in default_order if r not in ports)
        ports[role] = ref
    return ports, clean


def project(content):
    if not isinstance(content, dict) or not str(content.get("schema", "")).startswith("gx.candidate_cohort/"):
        return content
    candidates = content.get("candidates", [])
    cand = candidates[0] if candidates else {}
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "denominators": content.get("denominators"),
        "evaluation_id": cand.get("evaluation_id"),
        "evaluation_lineage": cand.get("evaluation_lineage"),
        "canonical_entity_key": cand.get("canonical_entity_key"),
        "closure": cand.get("closure"),
        "topology_evidence": cand.get("topology_evidence"),
        "verdicts": cand.get("verdicts"),
        "raw_measurements": cand.get("raw_measurements"),
        "scores": cand.get("scores", []),
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def register(ctx):
    ctx.capabilities.add_manifest("methods/af2-macrocycle-cofold-eval.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
