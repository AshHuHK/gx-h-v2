"""Offline SSD GPU OTeam-AI4S/NACraft plugin (RNA/DNA aptamer design & protein design)."""
import math

APTAMER_METHOD = "nacraft-aptamer-design@2"
PROTEIN_METHOD = "nacraft-protein-design@2"

APTAMER_MODES = ("de_novo", "similarity_guided", "target_selective", "motif_scaffold")
PROTEIN_MODES = ("de_novo", "similarity_guided", "target_selective", "motif_scaffold", "conf_change")
APTAMER_POLYMERS = ("rna", "dna")

APTAMER_ALLOWED = frozenset({
    "mode",
    "polymer_type",
    "length",
    "target_chain",
    "target_entities",
    "negative_target_entities",
    "init_seq",
    "similarity_strength",
    "contact_target_asym_id",
    "anti_contact_target_asym_id",
    "contact_strength",
    "anti_contact_strength",
    "contact_loss",
    "radius_gyr_strength",
    "early_stopping",
    "recycles",
    "num_designs",
    "refold_samples",
    "redesign_seqs",
    "redesign_temperature",
    "seed",
})

PROTEIN_ALLOWED = frozenset({
    "mode",
    "length",
    "target_chain",
    "target_entities",
    "negative_target_entities",
    "init_seq",
    "similarity_strength",
    "contact_target_asym_id",
    "anti_contact_target_asym_id",
    "contact_strength",
    "anti_contact_strength",
    "contact_loss",
    "helix_bias_strength",
    "sheet_bias_strength",
    "conf_change_strength",
    "radius_gyr_strength",
    "early_stopping",
    "recycles",
    "num_designs",
    "refold_samples",
    "redesign_seqs",
    "redesign_temperature",
    "seed",
})


def _check_bool_str(name, val):
    if isinstance(val, bool) or not isinstance(val, str) or val.strip().lower() not in ("true", "false"):
        raise ValueError(f"{name} must be the string 'true' or 'false'")
    return val.strip().lower()


def _check_safe_str(name, val):
    if not isinstance(val, str) or val.startswith("-"):
        raise ValueError(f"{name} must be a string not starting with '-'")
    return val.strip()


def _check_int(name, val, lo, hi=None):
    if isinstance(val, bool) or not isinstance(val, int) or val < lo or (hi is not None and val > hi):
        bound = f"[{lo}, {hi}]" if hi is not None else f">= {lo}"
        raise ValueError(f"{name} must be an integer {bound}")
    return val


def _check_float(name, val, lo, hi=None, *, strict_lo=False):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    fval = float(val)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be a finite number")
    if (strict_lo and fval <= lo) or (not strict_lo and fval < lo) or (hi is not None and fval > hi):
        op = ">" if strict_lo else ">="
        bound = f"in [{lo}, {hi}]" if hi is not None else f"{op} {lo}"
        raise ValueError(f"{name} must be a finite number {bound}")
    return fval


def _check_common_params(given, *, modes, is_aptamer):
    mode = given.get("mode", "de_novo")
    if mode not in modes:
        raise ValueError(f"mode must be one of {list(modes)}")
    given["mode"] = mode

    if is_aptamer:
        ptype = given.get("polymer_type", "rna")
        if ptype not in APTAMER_POLYMERS:
            raise ValueError(f"polymer_type must be one of {list(APTAMER_POLYMERS)}")
        given["polymer_type"] = ptype

    given["length"] = _check_int("length", given.get("length", 36 if is_aptamer else 65), 1)
    for sname in ("target_chain", "target_entities", "negative_target_entities", "init_seq"):
        given[sname] = _check_safe_str(sname, given.get(sname, ""))

    given["similarity_strength"] = _check_float("similarity_strength", given.get("similarity_strength", 0.3), 0.0)
    given["contact_target_asym_id"] = _check_int("contact_target_asym_id", given.get("contact_target_asym_id", 0), 0)
    given["anti_contact_target_asym_id"] = _check_int("anti_contact_target_asym_id", given.get("anti_contact_target_asym_id", 0), 0)
    given["contact_strength"] = _check_float("contact_strength", given.get("contact_strength", 1.0), 0.0)
    given["anti_contact_strength"] = _check_float("anti_contact_strength", given.get("anti_contact_strength", 1.0), 0.0)
    given["contact_loss"] = _check_bool_str("contact_loss", given.get("contact_loss", "true"))
    given["radius_gyr_strength"] = _check_float("radius_gyr_strength", given.get("radius_gyr_strength", 0.0), 0.0)
    given["early_stopping"] = _check_bool_str("early_stopping", given.get("early_stopping", "true"))
    given["recycles"] = _check_int("recycles", given.get("recycles", 0), 0)
    given["num_designs"] = _check_int("num_designs", given.get("num_designs", 1), 1)
    given["refold_samples"] = _check_int("refold_samples", given.get("refold_samples", 5), 1)
    given["redesign_seqs"] = _check_int("redesign_seqs", given.get("redesign_seqs", 0), 0)
    given["redesign_temperature"] = _check_float("redesign_temperature", given.get("redesign_temperature", 0.1), 0.0, strict_lo=True)
    given["seed"] = _check_int("seed", given.get("seed", 1), 1)

    if not is_aptamer:
        given["helix_bias_strength"] = _check_float("helix_bias_strength", given.get("helix_bias_strength", 0.0), 0.0)
        given["sheet_bias_strength"] = _check_float("sheet_bias_strength", given.get("sheet_bias_strength", 0.0), 0.0)
        given["conf_change_strength"] = _check_float("conf_change_strength", given.get("conf_change_strength", 1.0), 0.0)

    if mode == "similarity_guided":
        if not given["init_seq"]:
            raise ValueError("mode=similarity_guided requires a non-empty init_seq matching length")
        if len(given["init_seq"]) != given["length"]:
            raise ValueError(f"init_seq length ({len(given['init_seq'])}) must match length ({given['length']})")
        if is_aptamer:
            allowed_chars = set("ACGU") if given["polymer_type"] == "rna" else set("ACGT")
            bad = sorted(set(given["init_seq"].upper()) - allowed_chars)
            if bad:
                raise ValueError(f"init_seq contains invalid {given['polymer_type']} symbols: {''.join(bad)}")
    elif given["init_seq"] and len(given["init_seq"]) != given["length"]:
        raise ValueError(f"init_seq length ({len(given['init_seq'])}) must match length ({given['length']})")

    if mode == "target_selective" and not given["negative_target_entities"]:
        raise ValueError("mode=target_selective requires non-empty negative_target_entities")
    if mode == "conf_change" and not given["negative_target_entities"]:
        raise ValueError("mode=conf_change requires state-1 entities in negative_target_entities")
    return given


def _aptamer_parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - APTAMER_ALLOWED)
    if unknown:
        raise ValueError(f"{APTAMER_METHOD} takes no parameter(s) {unknown}")
    return _check_common_params(given, modes=APTAMER_MODES, is_aptamer=True)


def _protein_parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - PROTEIN_ALLOWED)
    if unknown:
        raise ValueError(f"{PROTEIN_METHOD} takes no parameter(s) {unknown}")
    return _check_common_params(given, modes=PROTEIN_MODES, is_aptamer=False)


def _validate_inputs(clean, inputs):
    if len(inputs) > 3:
        raise ValueError("Supply at most 3 inputs: [structure?], [target_spec?], [msa_data?]")
    if clean["mode"] == "motif_scaffold" and len(inputs) == 0:
        raise ValueError("mode=motif_scaffold requires a motif PDB/mmCIF structure input")
    if len(inputs) == 0 and not clean["target_entities"]:
        raise ValueError("Supply either a target structure input or non-empty target_entities")


def _classify_input_ref(ctx, ref):
    try:
        info = ctx.describe(ref)
    except Exception:
        return None
    rel = str(info.get("rel_path") or "").lower()
    kind = str(info.get("kind") or "").lower()
    media = str(info.get("media_type") or "").lower()
    schema_ref = str(info.get("schema_ref") or "").lower()
    if rel.endswith((".pdb", ".cif", ".mmcif", ".ent")) or "pdb" in kind or "mmcif" in kind or "structure" in kind:
        return "structure"
    if schema_ref.startswith("gx.target_spec/"):
        return "target_spec"
    if rel.endswith(".json") or media == "application/json" or "json" in kind or "msa" in kind:
        try:
            doc = ctx.read_json(ref)
            if isinstance(doc, dict):
                if doc.get("dialect") == "alphafold3" or isinstance(doc.get("sequences"), list):
                    return "msa_data"
                if (
                    str(doc.get("schema") or "").startswith("gx.target_spec/")
                    or "target_chain_id" in doc
                    or "target_id" in doc
                    or "entities" in doc
                ):
                    return "target_spec"
        except Exception:
            if "msa" in kind or rel.endswith("data.json"):
                return "msa_data"
    return None


def _bind_inputs(ctx, refs, clean):
    if len(refs) > 3:
        raise ValueError("Supply at most 3 inputs: [structure?], [target_spec?], [msa_data?]")
    bound = {}
    role_order = ("structure", "target_spec", "msa_data")
    for ref in refs:
        role = _classify_input_ref(ctx, ref)
        if role is None:
            remaining = [r for r in role_order if r not in bound]
            if not remaining:
                raise ValueError("Too many inputs supplied")
            role = remaining[0]
        elif role in bound:
            raise ValueError(f"Duplicate {role!r} input supplied")
        bound[role] = ref
    if clean["mode"] == "motif_scaffold" and "structure" not in bound:
        raise ValueError("mode=motif_scaffold requires a motif PDB/mmCIF structure input")
    if "structure" not in bound and not clean["target_entities"]:
        raise ValueError("Supply either a target structure input or non-empty target_entities")
    return bound, clean


def validate_aptamer(ctx, capability, inputs, parameters, *, producers):
    clean = _aptamer_parameters(parameters)
    _validate_inputs(clean, inputs)


def bind_aptamer(ctx, capability, refs, parameters):
    clean = _aptamer_parameters(parameters)
    return _bind_inputs(ctx, refs, clean)


def validate_protein(ctx, capability, inputs, parameters, *, producers):
    clean = _protein_parameters(parameters)
    _validate_inputs(clean, inputs)


def bind_protein(ctx, capability, refs, parameters):
    clean = _protein_parameters(parameters)
    return _bind_inputs(ctx, refs, clean)


def _project_cohort(content):
    candidates = content.get("candidates") or []
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "chain_mapping": content.get("chain_mapping"),
        "denominators": content.get("denominators"),
        "candidate_ids": [c.get("candidate_id") for c in candidates if isinstance(c, dict)],
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def _project_summary(content):
    if not isinstance(content, dict):
        return content
    if content.get("schema") == "gx.candidate_cohort/4":
        return _project_cohort(content)
    if content.get("schema") not in ("gx.nacraft_aptamer_design/1", "gx.nacraft_protein_design/1"):
        return content
    return {
        "schema": content["schema"],
        "mode": content.get("mode"),
        "polymer_type": content.get("polymer_type"),
        "checkpoint": content.get("checkpoint"),
        "msa_accounting": content.get("msa_accounting"),
        "settings": content.get("settings"),
        "denominators": content.get("denominators"),
        "best": content.get("best"),
        "summary_stats": content.get("summary_stats"),
        "elapsed_seconds": content.get("elapsed_seconds"),
        "read_full_record_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def _nacraft_dependencies(capability, executable, *, probe):
    return probe(
        executable,
        {"gx-bio-entity": ">=1.0.0", "gemmi": ">=0.7.0", "numpy": ">=1.24"},
        content_digest_packages=["gx-bio-entity"],
    )


def register(ctx):
    ctx.capabilities.add_manifest("methods/nacraft-aptamer-design.json")
    ctx.capabilities.add_manifest("methods/nacraft-protein-design.json")
    ctx.goal_methods.register(
        APTAMER_METHOD,
        validate=validate_aptamer,
        bind=bind_aptamer,
        project=_project_summary,
        dependencies=_nacraft_dependencies,
    )
    ctx.goal_methods.register(
        PROTEIN_METHOD,
        validate=validate_protein,
        bind=bind_protein,
        project=_project_summary,
        dependencies=_nacraft_dependencies,
    )
