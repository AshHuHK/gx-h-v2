"""Audited Protenix base 20250630 v1.0.0 orthogonal macrocycle co-folding and evaluation (@4)."""
import math

METHOD = "protenix-20250630-macrocycle-cofold-eval@4"
ROLES = ("structure", "target_spec", "evaluation_criteria", "target_msa", "parent_cohort")
REQUIRED_GOVERNED_ROLES = ("target_spec", "evaluation_criteria")
MODES = ("auto", "monomer", "complex")
CYCLIC_OPTS = ("inherit", "true", "false")
ALLOWED_PARAMS = frozenset({
    "mode",
    "cyclic",
    "binder_chain",
    "parent_member_id",
    "seeds",
    "cycle",
    "step",
    "samples",
    "hotspot_contact_cutoff",
    "forbidden_clearance_angstrom",
})


def _norm_opt(name, val):
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, str) and val.strip().lower() in CYCLIC_OPTS:
        return val.strip().lower()
    raise ValueError(f"{name} must be one of {list(CYCLIC_OPTS)}")


def _parameters(parameters):
    given = dict(parameters)
    given.setdefault("parent_member_id", "")
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")
    if given.get("mode") not in MODES:
        raise ValueError(f"mode must be one of {list(MODES)}")
    given["cyclic"] = _norm_opt("cyclic", given.get("cyclic", "inherit"))
    for sname in ("binder_chain", "parent_member_id"):
        sval = given.get(sname, "")
        if not isinstance(sval, str) or sval.startswith("-") or len(sval) > 128:
            raise ValueError(f"{sname} must be a string (<=128 chars) not starting with '-'")
        given[sname] = sval.strip()
    seeds = str(given.get("seeds", "101")).strip()
    if not seeds or not all(part.strip().isdigit() for part in seeds.split(",")):
        raise ValueError("seeds must be a comma-separated list of non-negative integers")
    given["seeds"] = seeds
    for name, lo, hi in (("cycle", 1, 10), ("step", 10, 400), ("samples", 1, 5)):
        val = given.get(name)
        if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
            raise ValueError(f"{name} must be an integer from {lo} to {hi}")
    cutoff = given.get("hotspot_contact_cutoff", 4.0)
    if isinstance(cutoff, bool) or not isinstance(cutoff, (int, float)) or not math.isfinite(float(cutoff)) or not (0.5 <= float(cutoff) <= 100.0):
        raise ValueError("hotspot_contact_cutoff must be a finite number in [0.5, 100]")
    forb = given.get("forbidden_clearance_angstrom", -1.0)
    if isinstance(forb, bool) or not isinstance(forb, (int, float)) or not math.isfinite(float(forb)):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or in (0, 100]")
    if float(forb) != -1.0 and not (0.0 < float(forb) <= 100.0):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or in (0, 100]")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3, 4, 5):
        raise ValueError("Supply 2..5 inputs: [structure, target_spec, evaluation_criteria?, target_msa?, parent_cohort?]")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) == 2:
        return {"structure": refs[0], "target_spec": refs[1], "evaluation_criteria": refs[1], "target_msa": refs[1], "parent_cohort": refs[1]}, clean
    if len(refs) == 3:
        return {"structure": refs[0], "target_spec": refs[1], "evaluation_criteria": refs[2], "target_msa": refs[1], "parent_cohort": refs[1]}, clean
    if len(refs) == 4:
        optional = "target_msa"
        if ctx is not None:
            meta = ctx.describe(refs[3])
            kind = str(meta.get("kind") or "").removeprefix("file:")
            if kind in ("gx_candidate_cohort", "candidate_cohort"):
                optional = "parent_cohort"
            elif ("json" in str(meta.get("media_type") or "").lower()
                  or str(meta.get("rel_path") or "").lower().endswith(".json")
                  or meta.get("media_type") in (None, "", "application/octet-stream")):
                try:
                    doc = ctx.read_json(refs[3])
                except ValueError:
                    doc = None
                if isinstance(doc, dict) and str(doc.get("schema") or "").startswith("gx.candidate_cohort/"):
                    optional = "parent_cohort"
        ports = {"structure": refs[0], "target_spec": refs[1], "evaluation_criteria": refs[2],
                 "target_msa": refs[1], "parent_cohort": refs[1]}
        ports[optional] = refs[3]
        return ports, clean
    if len(refs) == 5:
        return {"structure": refs[0], "target_spec": refs[1], "evaluation_criteria": refs[2], "target_msa": refs[3], "parent_cohort": refs[4]}, clean
    raise ValueError("Supply 2, 3, 4, or 5 inputs")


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
        "mapping_denominators": cand.get("mapping_denominators"),
        "raw_measurements": cand.get("raw_measurements"),
        "scores": cand.get("scores", []),
        "filters": cand.get("filters", []),
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def register(ctx):
    ctx.capabilities.add_manifest("methods/protenix-20250630-macrocycle-cofold-eval.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
