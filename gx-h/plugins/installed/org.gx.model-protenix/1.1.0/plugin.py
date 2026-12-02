"""Orthogonal topology-preserving Protenix v2 cyclic macrocycle co-folding and evaluation.

Input roles (2, 3, or 4 inputs):
- ``structure`` (required): macrocycle monomer (e.g. 6BEN) or target+macrocycle complex
- ``target_spec`` (required, governed): gx.target_spec/1 or gx.target_spec/2
- ``evaluation_criteria`` (optional, governed): gx.evaluation_criteria/2 (falls back to target_spec)
- ``target_msa`` (optional): A3M (msa/A.a3m) or AF3 data.json from af3-msa-template-search@1
  for target chain MSA reuse while keeping the cyclic peptide chain strictly at empty MSA
  (falls back to target_spec when single-sequence mode is requested).
"""
import math

METHOD = "protenix-macrocycle-cofold-eval@1"
ROLES = ("structure", "target_spec", "evaluation_criteria", "target_msa")
REQUIRED_GOVERNED_ROLES = ("target_spec", "evaluation_criteria")
MODES = ("auto", "monomer", "complex")
CYCLIC_OPTS = ("inherit", "true", "false")
ALLOWED_PARAMS = frozenset({
    "mode",
    "cyclic",
    "binder_chain",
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

    if given.get("mode") not in MODES:
        raise ValueError(f"mode must be one of {list(MODES)}")
    given["cyclic"] = _norm_opt("cyclic", given.get("cyclic", "inherit"))

    binder_chain = given.get("binder_chain", "")
    if not isinstance(binder_chain, str) or binder_chain.startswith("-"):
        raise ValueError("binder_chain must be a string not starting with '-'")
    given["binder_chain"] = binder_chain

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
    if len(inputs) not in (2, 3, 4):
        raise ValueError("Supply [structure, target_spec], [..., evaluation_criteria], or [..., evaluation_criteria, target_msa]")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) == 2:
        return {"structure": refs[0], "target_spec": refs[1], "evaluation_criteria": refs[1], "target_msa": refs[1]}, clean
    if len(refs) == 3:
        return {"structure": refs[0], "target_spec": refs[1], "evaluation_criteria": refs[2], "target_msa": refs[1]}, clean
    if len(refs) == 4:
        return {"structure": refs[0], "target_spec": refs[1], "evaluation_criteria": refs[2], "target_msa": refs[3]}, clean
    raise ValueError("Supply 2, 3, or 4 inputs")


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
        "msa_reuse": content.get("msa_reuse"),
        "denominators": content.get("denominators"),
        "evaluation_id": cand.get("evaluation_id"),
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
    ctx.capabilities.add_manifest("methods/protenix-macrocycle-cofold-eval.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
