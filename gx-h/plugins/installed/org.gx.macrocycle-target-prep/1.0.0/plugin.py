"""Prepare any protein structure for universal cyclic macrocycle design.

One required input role: ``structure`` (mmCIF or PDB, plain or gzipped).
Accepts any compliant protein or peptide target with zero target whitelist.
Refuses invalid parameters or missing explicit hotspot/forbidden coordinates loudly.
"""
METHOD = "macrocycle-target-prep@1"
CHEMISTRIES = ("head_to_tail_amide", "disulfide", "sidechain_lactam", "linear")
SCHEMES = ("author", "label", "uniprot")
ALLOWED_PARAMS = frozenset({
    "target_id",
    "target_chains",
    "hotspots",
    "forbidden_residues",
    "forbidden_clearance_angstrom",
    "chemistry",
    "length_min",
    "length_max",
    "excluded_amino_acids",
    "target_sequence",
    "numbering_scheme",
})


def _parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")

    target_id = given.get("target_id")
    if not isinstance(target_id, str) or not target_id.strip() or len(target_id) > 128:
        raise ValueError("target_id must be a non-empty string of at most 128 characters")
    if target_id.startswith("-"):
        raise ValueError("target_id must not start with '-'")

    for name in ("target_chains", "hotspots", "forbidden_residues", "excluded_amino_acids", "target_sequence"):
        val = given.get(name)
        if not isinstance(val, str):
            raise ValueError(f"{name} must be a string")
        if val.startswith("-"):
            raise ValueError(f"{name} must not start with '-'")

    clearance = given.get("forbidden_clearance_angstrom")
    if isinstance(clearance, bool) or not isinstance(clearance, (int, float)) or not (0.0 < float(clearance) <= 100.0):
        raise ValueError("forbidden_clearance_angstrom must be a number in (0, 100]")

    chemistry = given.get("chemistry")
    if chemistry not in CHEMISTRIES:
        raise ValueError(f"chemistry must be one of {list(CHEMISTRIES)}")

    low, high = given.get("length_min"), given.get("length_max")
    for name, val in (("length_min", low), ("length_max", high)):
        if isinstance(val, bool) or not isinstance(val, int) or not (3 <= val <= 128):
            raise ValueError(f"{name} must be an integer from 3 to 128")
    if low > high:
        raise ValueError("length_min must not exceed length_max")

    scheme = given.get("numbering_scheme")
    if scheme not in SCHEMES:
        raise ValueError(f"numbering_scheme must be one of {list(SCHEMES)}")

    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 1:
        raise ValueError("Supply exactly one target structure artifact (mmCIF or PDB)")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) != 1:
        raise ValueError("Supply exactly one target structure artifact")
    return {"structure": refs[0]}, clean


def project(content):
    if not isinstance(content, dict):
        return content
    if content.get("schema") == "gx.target_spec/1":
        entities = content.get("entities", [])
        return {
            "schema": content["schema"],
            "target_id": content.get("target_id"),
            "target_chains": [e.get("chain") for e in entities if e.get("role") == "target"],
            "entity_lengths": {e.get("chain"): len(e.get("sequence", "")) for e in entities},
            "hotspot_count": len(content.get("hotspot_residues", [])),
            "forbidden_count": len(content.get("forbidden_residues", [])),
            "forbidden_clearance_angstrom": content.get("forbidden_clearance_angstrom"),
            "design_constraints": content.get("design_constraints"),
            "numbering": content.get("numbering", []),
            "screening": content.get("screening"),
            "read_full_spec_with": "gx_read_artifact",
        }
    return content


def register(ctx):
    ctx.capabilities.add_manifest("methods/macrocycle-target-prep.json")
    ctx.goal_methods.register(METHOD, validate=validate, bind=bind, project=project)
