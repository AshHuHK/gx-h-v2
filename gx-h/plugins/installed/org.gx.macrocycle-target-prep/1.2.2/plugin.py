"""Prepare any protein structure for universal cyclic macrocycle design (v5).

One required input role: ``structure`` (mmCIF or PDB, plain or gzipped).
Accepts any compliant protein or peptide target with zero target whitelist.
Preserves PDB insertion codes (e.g. 52 vs 52A) end-to-end in target-spec.json
numbering explicit_map, hotspot_residues, forbidden_residues, prepared-target.cif,
and residue-crosswalk.json.
Enforces explicit hotspot_origin provenance, refuses contradictory hotspot/origin/gate
combinations fail-closed, and emits prepared-target.cif, target-spec.json (gx.target_spec/2),
evaluation-criteria.json (gx.evaluation_criteria/2), and residue-crosswalk.json.
"""
import math

METHOD = "macrocycle-target-prep@5"
REQUIRED_GOVERNED_ROLES = ()
CHEMISTRIES = ("head_to_tail_amide", "disulfide", "sidechain_lactam", "linear")
SCHEMES = ("author", "label", "uniprot")
HOTSPOT_ORIGINS = ("", "pi_specified", "researcher_explicit", "auto_surface_heuristic")
SITE_CONTACT_MODES = ("auto", "true", "false")
BOOL_STRS = ("false", "true")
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
    "hotspot_origin",
    "require_site_contact",
    "min_hotspot_hits",
    "min_hotspot_coverage",
    "require_pose_preservation",
    "max_pose_rmsd_angstrom",
    "goal_version",
    "branch_revision",
    "divergence_adjudication_policy",
})


def _norm_bool_choice(name, val, *, allow_auto=False):
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, str):
        low = val.strip().lower()
        allowed = SITE_CONTACT_MODES if allow_auto else BOOL_STRS
        if low in allowed:
            return low
    opts = list(SITE_CONTACT_MODES if allow_auto else BOOL_STRS)
    raise ValueError(f"{name} must be one of {opts}")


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

    for name in ("target_chains", "hotspots", "forbidden_residues", "excluded_amino_acids", "target_sequence", "branch_revision"):
        val = given.get(name)
        if not isinstance(val, str):
            raise ValueError(f"{name} must be a string")
        if val.startswith("-"):
            raise ValueError(f"{name} must not start with '-'")

    clearance = given.get("forbidden_clearance_angstrom")
    if isinstance(clearance, bool) or not isinstance(clearance, (int, float)) or not math.isfinite(float(clearance)) or not (0.0 < float(clearance) <= 100.0):
        raise ValueError("forbidden_clearance_angstrom must be a finite number in (0, 100]")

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

    origin = given.get("hotspot_origin")
    if not isinstance(origin, str) or origin not in HOTSPOT_ORIGINS:
        raise ValueError(f"hotspot_origin must be one of {list(HOTSPOT_ORIGINS)}")

    req_site = _norm_bool_choice("require_site_contact", given.get("require_site_contact"), allow_auto=True)
    given["require_site_contact"] = req_site

    req_pose = _norm_bool_choice("require_pose_preservation", given.get("require_pose_preservation"), allow_auto=False)
    given["require_pose_preservation"] = req_pose

    min_hits = given.get("min_hotspot_hits")
    if isinstance(min_hits, bool) or not isinstance(min_hits, int) or not (0 <= min_hits <= 1000):
        raise ValueError("min_hotspot_hits must be an integer from 0 to 1000")

    min_cov = given.get("min_hotspot_coverage")
    if isinstance(min_cov, bool) or not isinstance(min_cov, (int, float)) or not math.isfinite(float(min_cov)) or not (0.0 <= float(min_cov) <= 1.0):
        raise ValueError("min_hotspot_coverage must be a finite number in [0.0, 1.0]")

    max_rmsd = given.get("max_pose_rmsd_angstrom")
    if isinstance(max_rmsd, bool) or not isinstance(max_rmsd, (int, float)) or not math.isfinite(float(max_rmsd)) or not (0.0 < float(max_rmsd) <= 100.0):
        raise ValueError("max_pose_rmsd_angstrom must be a finite number in (0, 100]")

    policy = given.setdefault("divergence_adjudication_policy", "unanimous_pass")
    if policy not in ("unanimous_pass", "conformer_scoped_unanimous"):
        raise ValueError("divergence_adjudication_policy must be unanimous_pass or conformer_scoped_unanimous")

    goal_ver = given.get("goal_version")
    if isinstance(goal_ver, bool) or not isinstance(goal_ver, int) or goal_ver < 1:
        raise ValueError("goal_version must be an integer >= 1")

    # Contradiction checks between hotspots, hotspot_origin, and require_site_contact
    has_hotspots = bool(given["hotspots"].strip()) and given["hotspots"].strip() != "[]"
    resolved_origin = origin or ("researcher_explicit" if has_hotspots else "auto_surface_heuristic")
    if not has_hotspots and resolved_origin in ("pi_specified", "researcher_explicit"):
        raise ValueError(
            f"Contradictory hotspot parameters: hotspot_origin={resolved_origin!r} requires non-empty hotspots"
        )
    if has_hotspots and resolved_origin == "auto_surface_heuristic":
        raise ValueError(
            "Contradictory hotspot parameters: hotspot_origin='auto_surface_heuristic' cannot be paired with explicit hotspots"
        )
    if req_site == "true" and resolved_origin == "auto_surface_heuristic":
        raise ValueError(
            "Refused: require_site_contact='true' is forbidden when hotspot_origin='auto_surface_heuristic'"
        )
    if req_site == "true" and not has_hotspots:
        raise ValueError("Refused: require_site_contact='true' requires explicit non-empty hotspots")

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
    if content.get("schema") in ("gx.target_spec/1", "gx.target_spec/2"):
        entities = content.get("entities", [])
        out = {
            "schema": content["schema"],
            "target_id": content.get("target_id"),
            "target_chains": [e.get("chain") for e in entities if e.get("role") == "target"],
            "entity_lengths": {e.get("chain"): len(e.get("sequence", "")) for e in entities},
            "hotspot_origin": content.get("hotspot_origin"),
            "hotspot_count": len(content.get("hotspot_residues", [])),
            "forbidden_count": len(content.get("forbidden_residues", [])),
            "forbidden_clearance_angstrom": content.get("forbidden_clearance_angstrom"),
            "design_constraints": content.get("design_constraints"),
            "evaluation_criteria": content.get("evaluation_criteria"),
            "numbering": content.get("numbering", []),
            "screening": content.get("screening"),
            "read_full_spec_with": "gx_read_artifact",
        }
        return out
    if content.get("schema") in ("gx.evaluation_criteria/1", "gx.evaluation_criteria/2"):
        return {
            "schema": content["schema"],
            "target_id": content.get("target_id"),
            "criteria_version": content.get("criteria_version"),
            "divergence_adjudication_policy": content.get("divergence_adjudication_policy", "unanimous_pass"),
            "frozen_at_goal_version": content.get("frozen_at_goal_version"),
            "frozen_at_branch_revision": content.get("frozen_at_branch_revision"),
            "target_spec_sha256": content.get("target_spec_sha256"),
            "applicable_scope": content.get("applicable_scope"),
            "dimensions": content.get("dimensions"),
            "confidence_gates": content.get("confidence_gates"),
            "read_full_criteria_with": "gx_read_artifact",
        }
    return content


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def register(ctx):
    ctx.capabilities.add_manifest("methods/macrocycle-target-prep.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
