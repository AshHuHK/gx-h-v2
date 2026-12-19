"""Unified target structure preparation for cyclic macrocycle design (`macrocycle-target-prep@7`).

Backed by Gemmi + PEP 660 `gx_bio_entity` and declarative `parameter_specs`.
"""

METHOD = "macrocycle-target-prep@7"
REQUIRED_GOVERNED_ROLES = ()


def _parameters(parameters):
    """Cross-parameter and domain invariants not expressible in flat scalar parameter_specs."""
    given = dict(parameters)
    target_id = given["target_id"]
    if not target_id.strip() or target_id.startswith("-"):
        raise ValueError("target_id must be a non-empty string not starting with '-'")
    for name in ("target_chains", "hotspots", "forbidden_residues", "excluded_amino_acids", "target_sequence", "branch_revision"):
        if given[name].startswith("-"):
            raise ValueError(f"{name} must not start with '-'")
    if float(given["forbidden_clearance_angstrom"]) <= 0.0:
        raise ValueError("forbidden_clearance_angstrom must be a finite number > 0")
    if given["length_min"] > given["length_max"]:
        raise ValueError("length_min must not exceed length_max")
    if float(given["max_pose_rmsd_angstrom"]) <= 0.0:
        raise ValueError("max_pose_rmsd_angstrom must be a finite number > 0")
    has_hotspots = bool(given["hotspots"].strip())
    origin = given["hotspot_origin"]
    if not has_hotspots and origin in ("pi_specified", "researcher_explicit"):
        raise ValueError(f"hotspot_origin={origin!r} requires non-empty hotspots")
    if has_hotspots and origin == "auto_surface_heuristic":
        raise ValueError("hotspot_origin='auto_surface_heuristic' conflicts with explicit hotspots")
    if given["require_site_contact"] == "true" and (origin == "auto_surface_heuristic" or not has_hotspots):
        raise ValueError("require_site_contact='true' requires explicit hotspots with pi_specified or researcher_explicit origin")
    return given


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 1:
        raise ValueError("Supply exactly one input structure [structure]")
    _parameters(parameters)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) != 1:
        raise ValueError("Supply exactly one input structure [structure]")
    return {"structure": refs[0]}, clean


def project(content):
    if not isinstance(content, dict):
        return content
    schema = content.get("schema", "")
    if schema == "gx.target_spec/2":
        return {
            "schema": schema,
            "target_id": content.get("target_id"),
            "entities": content.get("entities"),
            "hotspot_origin": content.get("hotspot_origin"),
            "hotspot_count": len(content.get("hotspot_residues") or ()),
            "forbidden_count": len(content.get("forbidden_residues") or ()),
            "design_constraints": content.get("design_constraints"),
            "structure": content.get("structure"),
        }
    if schema == "gx.macrocycle-residue-crosswalk/2":
        return {
            "schema": schema,
            "target_id": content.get("target_id"),
            "selected_target_chains": content.get("selected_target_chains"),
            "target_residue_count": content.get("target_residue_count"),
            "hotspot_count": content.get("hotspot_count"),
            "forbidden_count": content.get("forbidden_count"),
            "offset_gap_count": content.get("offset_gap_count"),
            "applicable_scope": content.get("applicable_scope"),
        }
    return content


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def register(ctx):
    ctx.capabilities.add_manifest("methods/macrocycle-target-prep.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
