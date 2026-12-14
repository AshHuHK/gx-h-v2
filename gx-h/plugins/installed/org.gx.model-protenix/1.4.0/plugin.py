"""Unified Protenix 20250630 Orthogonal Macrocycle Co-Folding Plugin (`protenix-20250630-macrocycle-cofold-eval@6`)."""
import math

METHOD = "protenix-20250630-macrocycle-cofold-eval@6"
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
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")
    if given.get("mode", "auto") not in MODES:
        raise ValueError(f"mode must be one of {list(MODES)}")
    given["mode"] = given.get("mode", "auto")
    given["cyclic"] = _norm_opt("cyclic", given.get("cyclic", "inherit"))
    for sname in ("binder_chain", "parent_member_id"):
        sval = given.get(sname, "")
        if not isinstance(sval, str) or sval.startswith("-"):
            raise ValueError(f"{sname} must be a string not starting with '-'")
        given[sname] = sval.strip()
    seeds = str(given.get("seeds", "101")).strip()
    if not seeds or not all(part.strip().isdigit() for part in seeds.split(",")):
        raise ValueError("seeds must be a comma-separated list of non-negative integers")
    given["seeds"] = seeds
    for name, lo in (("cycle", 1), ("step", 1), ("samples", 1)):
        val = given.get(name)
        if isinstance(val, bool) or not isinstance(val, int) or val < lo:
            raise ValueError(f"{name} must be an integer >= {lo}")
    cutoff = given.get("hotspot_contact_cutoff", 4.0)
    if isinstance(cutoff, bool) or not isinstance(cutoff, (int, float)) or not math.isfinite(float(cutoff)) or float(cutoff) <= 0.0:
        raise ValueError("hotspot_contact_cutoff must be a positive finite number")
    forb = given.get("forbidden_clearance_angstrom", -1.0)
    if isinstance(forb, bool) or not isinstance(forb, (int, float)) or not math.isfinite(float(forb)):
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or > 0")
    if float(forb) != -1.0 and float(forb) <= 0.0:
        raise ValueError("forbidden_clearance_angstrom must be -1.0 (inherit) or > 0")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3, 4, 5):
        raise ValueError("Supply 2..5 inputs: [structure, target_spec, evaluation_criteria?, target_msa?, parent_cohort?]")
    _parameters(parameters)


def _classify_optional_port(ctx, ref):
    if ctx is None:
        return None
    meta = ctx.describe(ref)
    kind = str(meta.get("kind") or "").removeprefix("file:").lower()
    rel = str(meta.get("rel_path") or "").lower()
    if kind in ("gx_evaluation_criteria", "evaluation_criteria") or "criteria" in rel:
        return "evaluation_criteria"
    if kind in ("gx_candidate_cohort", "candidate_cohort") or "cohort" in rel:
        return "parent_cohort"
    if kind in ("af3_input_json", "msa_features", "target_msa", "a3m") or "msa" in rel:
        return "target_msa"
    if rel.endswith(".json"):
        try:
            doc = ctx.read_json(ref)
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            sch = str(doc.get("schema") or "")
            if sch.startswith("gx.evaluation_criteria/"):
                return "evaluation_criteria"
            if sch.startswith("gx.candidate_cohort/"):
                return "parent_cohort"
            if doc.get("dialect") == "alphafold3" or "sequences" in doc:
                return "target_msa"
    return None


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) < 2 or len(refs) > 5:
        raise ValueError("Supply 2..5 inputs")
    ports = {"structure": refs[0], "target_spec": refs[1]}
    default_order = ("evaluation_criteria", "target_msa", "parent_cohort")
    for idx, ref in enumerate(refs[2:]):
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
    ctx.capabilities.add_manifest("methods/protenix-20250630-macrocycle-cofold-eval.json")
    ctx.goal_methods.register(
        METHOD,
        describe=describe,
        validate=validate,
        bind=bind,
        project=project,
    )
