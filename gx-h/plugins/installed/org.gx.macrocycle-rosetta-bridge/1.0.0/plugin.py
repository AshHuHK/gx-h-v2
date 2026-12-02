"""PyRosetta head-to-tail amide closure relaxation and format bridge for cyclic macrocycles.

Input roles:
- ``structure`` (required): target+binder complex mmCIF/PDB (e.g. from RFD4 or RFpeptides)
- ``target_spec`` (required, governed): gx.target_spec/1 or gx.target_spec/2
- ``sequence_cohort`` (optional): candidate-cohort.json or designed-sequences.json from
  mpnn-sequence-design@2; when omitted in a 2-input call, binds target_spec as fallback and
  closes/relaxes the native binder sequence (or explicit sequence_override).

Preserves 0 receptor mutations, strips terminal OXT, calibrates head-to-tail C(L)-N(1) bond
to [1.28, 1.38] A, separates parent raw connectivity from bridge-added _struct_conn via
distinct parent/child SHA-256 digests, and emits gx.candidate_cohort/4 + bridged-candidate.cif.
"""
METHOD = "rosetta-macrocycle-bridge@1"
ROLES = ("structure", "target_spec", "sequence_cohort")
REQUIRED_GOVERNED_ROLES = ("target_spec",)
ALLOWED_PARAMS = frozenset({
    "binder_chain",
    "sequence_override",
    "max_candidates",
    "relax_rounds",
    "seed",
})


def _parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")

    binder_chain = given.get("binder_chain", "")
    if not isinstance(binder_chain, str) or binder_chain.startswith("-"):
        raise ValueError("binder_chain must be a string not starting with '-'")
    given["binder_chain"] = binder_chain

    seq_ov = given.get("sequence_override", "")
    if not isinstance(seq_ov, str) or seq_ov.startswith("-"):
        raise ValueError("sequence_override must be an uppercase 1-letter sequence string or empty")
    given["sequence_override"] = seq_ov.strip().upper()

    max_cand = given.get("max_candidates", 4)
    if isinstance(max_cand, bool) or not isinstance(max_cand, int) or not (1 <= max_cand <= 32):
        raise ValueError("max_candidates must be an integer from 1 to 32")

    relax_rounds = given.get("relax_rounds", 1)
    if isinstance(relax_rounds, bool) or not isinstance(relax_rounds, int) or not (1 <= relax_rounds <= 5):
        raise ValueError("relax_rounds must be an integer from 1 to 5")

    seed = given.get("seed", 42)
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a non-negative integer")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) not in (2, 3):
        raise ValueError("Supply [structure, target_spec] or [structure, target_spec, sequence_cohort]")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) == 2:
        return {"structure": refs[0], "target_spec": refs[1], "sequence_cohort": refs[1]}, clean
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
        "receptor_immutability": content.get("receptor_immutability"),
        "denominators": content.get("denominators"),
        "candidate_ids": [c.get("candidate_id") for c in candidates],
        "top_candidate_closure": top.get("closure") if top else None,
        "top_candidate_verdicts": top.get("verdicts") if top else None,
        "top_candidate_topology_evidence": top.get("topology_evidence") if top else None,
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
