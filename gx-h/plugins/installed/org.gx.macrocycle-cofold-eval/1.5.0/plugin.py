"""Unified Boltz-2 cyclic macrocycle co-folding evaluator (`macrocycle-boltz2-cofold-eval@9`).

Backed by PEP 660 `gx_bio_entity`, Gemmi, `org.gx.bio-verifier@2.0.0`, and declarative `parameter_specs`.
"""

METHOD = "macrocycle-boltz2-cofold-eval@9"
REQUIRED_GOVERNED_ROLES = ("target_spec", "evaluation_criteria")


def _parameters(parameters):
    """Cross-parameter and domain invariants not expressible in flat scalar parameter_specs."""
    given = dict(parameters)
    for sname in ("parent_member_id", "binder_chain"):
        if given[sname].startswith("-"):
            raise ValueError(f"{sname} must be a string not starting with '-'")
    if float(given["hotspot_contact_cutoff"]) <= 0.0:
        raise ValueError("hotspot_contact_cutoff must be a positive finite number")
    for name in ("forbidden_clearance_angstrom", "max_pose_rmsd_angstrom"):
        fval = float(given[name])
        if fval != -1.0 and fval <= 0.0:
            raise ValueError(f"{name} must be -1.0 (inherit) or > 0")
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
        "chemical_identity": cand.get("chemical_identity"),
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
    ctx.capabilities.add_manifest("methods/macrocycle-boltz2-cofold-eval.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
