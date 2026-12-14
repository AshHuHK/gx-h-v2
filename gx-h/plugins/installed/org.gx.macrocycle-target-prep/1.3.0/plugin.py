"""Unified target structure preparation for cyclic macrocycle design (`macrocycle-target-prep@6`).

Backed by Gemmi + PEP 660 `gx_bio_entity` (zero hand-rolled parsers, zero arbitrary upper caps).
Accepts any protein or peptide structure in mmCIF or PDB format (plain or gzipped), preserves
PDB insertion codes (e.g. 52 vs 52A) end-to-end, enforces explicit hotspot_origin provenance,
and emits prepared-target.cif, gx.target_spec/2, gx.evaluation_criteria/2, and residue-crosswalk.json.
"""
import math

METHOD = "macrocycle-target-prep@6"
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

    target_id = given.get("target_id", "target")
    if not isinstance(target_id, str) or not target_id.strip():
        raise ValueError("target_id must be a non-empty string")
    if target_id.startswith("-"):
        raise ValueError("target_id must not start with '-'")
    given["target_id"] = target_id

    for name in ("target_chains", "hotspots", "forbidden_residues", "excluded_amino_acids", "target_sequence", "branch_revision"):
        val = given.get(name, "")
        if not isinstance(val, str):
            raise ValueError(f"{name} must be a string")
        if val.startswith("-"):
            raise ValueError(f"{name} must not start with '-'")
        given[name] = val

    clearance = given.get("forbidden_clearance_angstrom", 4.0)
    if isinstance(clearance, bool) or not isinstance(clearance, (int, float)) or not math.isfinite(float(clearance)) or float(clearance) <= 0.0:
        raise ValueError("forbidden_clearance_angstrom must be a finite number > 0")

    chemistry = given.get("chemistry", "head_to_tail_amide")
    if chemistry not in CHEMISTRIES:
        raise ValueError(f"chemistry must be one of {list(CHEMISTRIES)}")
    given["chemistry"] = chemistry

    low, high = given.get("length_min", 8), given.get("length_max", 14)
    for name, val in (("length_min", low), ("length_max", high)):
        if isinstance(val, bool) or not isinstance(val, int) or val < 3:
            raise ValueError(f"{name} must be an integer >= 3")
    if low > high:
        raise ValueError("length_min must not exceed length_max")

    scheme = given.get("numbering_scheme", "author")
    if scheme not in SCHEMES:
        raise ValueError(f"numbering_scheme must be one of {list(SCHEMES)}")
    given["numbering_scheme"] = scheme

    origin = given.get("hotspot_origin", "")
    if not isinstance(origin, str) or origin not in HOTSPOT_ORIGINS:
        raise ValueError(f"hotspot_origin must be one of {list(HOTSPOT_ORIGINS)}")
    given["hotspot_origin"] = origin

    req_site = _norm_bool_choice("require_site_contact", given.get("require_site_contact", "auto"), allow_auto=True)
    given["require_site_contact"] = req_site

    req_pose = _norm_bool_choice("require_pose_preservation", given.get("require_pose_preservation", "false"), allow_auto=False)
    given["require_pose_preservation"] = req_pose

    min_hits = given.get("min_hotspot_hits", 1)
    if isinstance(min_hits, bool) or not isinstance(min_hits, int) or min_hits < 0:
        raise ValueError("min_hotspot_hits must be an integer >= 0")

    min_cov = given.get("min_hotspot_coverage", 0.0)
    if isinstance(min_cov, bool) or not isinstance(min_cov, (int, float)) or not math.isfinite(float(min_cov)) or not (0.0 <= float(min_cov) <= 1.0):
        raise ValueError("min_hotspot_coverage must be a finite number in [0.0, 1.0]")

    max_rmsd = given.get("max_pose_rmsd_angstrom", 5.0)
    if isinstance(max_rmsd, bool) or not isinstance(max_rmsd, (int, float)) or not math.isfinite(float(max_rmsd)) or float(max_rmsd) <= 0.0:
        raise ValueError("max_pose_rmsd_angstrom must be a finite number > 0")

    policy = given.setdefault("divergence_adjudication_policy", "unanimous_pass")
    if policy not in ("unanimous_pass", "conformer_scoped_unanimous"):
        raise ValueError("divergence_adjudication_policy must be unanimous_pass or conformer_scoped_unanimous")

    has_hotspots = bool(given.get("hotspots", "").strip())
    if not has_hotspots and origin in ("pi_specified", "researcher_explicit"):
        raise ValueError(f"hotspot_origin={origin!r} requires non-empty hotspots")
    if has_hotspots and origin == "auto_surface_heuristic":
        raise ValueError("hotspot_origin='auto_surface_heuristic' conflicts with explicit hotspots")
    if req_site == "true" and (origin == "auto_surface_heuristic" or not has_hotspots):
        raise ValueError("require_site_contact='true' requires explicit hotspots with pi_specified or researcher_explicit origin")

    goal_ver = given.get("goal_version", 1)
    if isinstance(goal_ver, bool) or not isinstance(goal_ver, int) or goal_ver < 1:
        raise ValueError("goal_version must be a positive integer")
    given["goal_version"] = goal_ver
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
    ctx.goal_methods.register(
        METHOD,
        describe=describe,
        validate=validate,
        bind=bind,
        project=project,
    )
