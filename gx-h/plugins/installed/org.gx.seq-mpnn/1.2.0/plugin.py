"""Receptor-locked ProteinMPNN inverse folding (@3) supporting gx.target_spec/1 and gx.target_spec/2.

Upgrades in @3 (org.gx.seq-mpnn@1.2.0):
- Aligns official TargetSpec `design_constraints.fixed_residues[].number` + `scheme=author` crosswalk.
- Pre-dispatch multi-chain role verification inside BOTH `validate` and `bind` (0 jobs submitted
  when protected receptor chain A is declared without an explicit designable chain mapping).
- Supports legal single-chain design tasks (e.g. enzyme/monomer redesign declaring a designable
  chain and fixed functional sites without demanding a receptor chain).
"""
import math
import re

METHOD = "mpnn-sequence-design@3"
ROLES = ("structure", "target_spec")
REQUIRED_GOVERNED_ROLES = ("target_spec",)
WEIGHT_SETS = ("vanilla", "soluble", "ca")
PROTECTED_ROLES = ("target", "receptor", "scaffold")
DESIGNABLE_ROLES = ("binder", "design", "designed", "ligand_protein")
ALLOWED_PARAMS = frozenset({
    "num_sequences",
    "sampling_temp",
    "seed",
    "weights",
    "binder_chain",
    "omit_aas",
    "lock_receptor_chains",
    "fixed_positions",
    "allow_single_chain_redesign",
})


def _norm_bool_str(name, val):
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, str) and val.strip().lower() in ("true", "false"):
        return val.strip().lower()
    raise ValueError(f"{name} must be 'true' or 'false'")


def _parameters(parameters):
    given = dict(parameters)
    unknown = sorted(set(given) - ALLOWED_PARAMS)
    if unknown:
        raise ValueError(f"{METHOD} takes no parameter(s) {unknown}")

    num_seq = given.get("num_sequences")
    if isinstance(num_seq, bool) or not isinstance(num_seq, int) or not (1 <= num_seq <= 64):
        raise ValueError("num_sequences must be an integer from 1 to 64")

    temp = given.get("sampling_temp")
    if isinstance(temp, bool) or not isinstance(temp, (int, float)) or not math.isfinite(float(temp)) or not (0.0 < float(temp) <= 1.0):
        raise ValueError("sampling_temp must be a finite number in (0, 1]")

    seed = given.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ValueError("seed must be a non-negative integer")

    weights = given.get("weights")
    if weights not in WEIGHT_SETS:
        raise ValueError(f"weights must be one of {list(WEIGHT_SETS)}")

    binder_chain = given.get("binder_chain", "")
    if not isinstance(binder_chain, str) or binder_chain.startswith("-"):
        raise ValueError("binder_chain must be a string not starting with '-'")
    given["binder_chain"] = binder_chain

    omit_aas = given.get("omit_aas", "")
    if not isinstance(omit_aas, str) or omit_aas.startswith("-"):
        raise ValueError("omit_aas must be a string of 1-letter AA codes (or empty to inherit target_spec)")
    given["omit_aas"] = omit_aas

    given["lock_receptor_chains"] = _norm_bool_str("lock_receptor_chains", given.get("lock_receptor_chains", "true"))
    fixed_pos = given.get("fixed_positions", "")
    if not isinstance(fixed_pos, str) or fixed_pos.startswith("-"):
        raise ValueError("fixed_positions must be a string (e.g. 'B:3,5' or '3,5') not starting with '-'")
    given["fixed_positions"] = fixed_pos
    given["allow_single_chain_redesign"] = _norm_bool_str(
        "allow_single_chain_redesign", given.get("allow_single_chain_redesign", "false")
    )
    return given


def _quick_structure_chains(raw_bytes):
    """Lightweight deterministic chain ID extraction from mmCIF or PDB bytes (0 external deps)."""
    text = raw_bytes.decode("utf-8", errors="replace")
    chains = set()
    lines = text.splitlines()
    # Detect mmCIF _atom_site loop
    in_atom_loop = False
    cols = []
    auth_idx = None
    label_idx = None
    group_idx = None
    saw_cif_atom = False
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if s == "loop_":
            in_atom_loop = False
            cols = []
            j = i + 1
            while j < len(lines) and lines[j].strip().startswith("_"):
                cols.append(lines[j].strip().split()[0])
                j += 1
            if cols and any(c.startswith("_atom_site.") for c in cols):
                in_atom_loop = True
                auth_idx = cols.index("_atom_site.auth_asym_id") if "_atom_site.auth_asym_id" in cols else None
                label_idx = cols.index("_atom_site.label_asym_id") if "_atom_site.label_asym_id" in cols else None
                group_idx = cols.index("_atom_site.group_PDB") if "_atom_site.group_PDB" in cols else None
                i = j
                continue
        if in_atom_loop:
            if not s or s.startswith("#") or s.startswith("_") or s == "loop_" or s.startswith("data_"):
                in_atom_loop = False
                continue
            toks = s.split()
            if group_idx is not None and group_idx < len(toks) and toks[group_idx] not in ("ATOM", "HETATM"):
                i += 1
                continue
            c_idx = auth_idx if auth_idx is not None else label_idx
            if c_idx is not None and c_idx < len(toks):
                ch = toks[c_idx].strip()
                if ch and ch not in (".", "?"):
                    chains.add(ch)
                    saw_cif_atom = True
        i += 1
    if saw_cif_atom:
        return sorted(chains)
    for line in lines:
        if line.startswith("ATOM  ") and len(line) >= 22:
            ch = line[21].strip() or "A"
            chains.add(ch)
    return sorted(chains)


def _check_chain_mapping_pre_dispatch(ctx, struct_ref, spec_ref, clean, *, producers=None):
    """Validate target/receptor vs designable chain role mapping before submitting any Job."""
    prods = producers or {}
    if not isinstance(spec_ref, str) or spec_ref in prods:
        return
    try:
        spec = ctx.read_json(spec_ref)
    except Exception:
        return
    if not isinstance(spec, dict):
        return

    entities = spec.get("entities") or []
    protected_declared = [
        str(e.get("chain")).strip()
        for e in entities
        if isinstance(e, dict) and e.get("role") in PROTECTED_ROLES and e.get("chain")
    ]
    for tc in spec.get("target_chains") or []:
        if isinstance(tc, str) and tc.strip() and tc.strip() not in protected_declared:
            protected_declared.append(tc.strip())

    explicit_spec_designable = [
        str(e.get("chain")).strip()
        for e in entities
        if isinstance(e, dict) and e.get("role") in DESIGNABLE_ROLES and e.get("chain")
    ]
    cm = spec.get("chain_mapping") if isinstance(spec.get("chain_mapping"), dict) else {}
    dc = spec.get("design_constraints") if isinstance(spec.get("design_constraints"), dict) else {}
    for src_list in (cm.get("designable_chains"), dc.get("designable_chains")):
        if isinstance(src_list, list):
            for c in src_list:
                if isinstance(c, str) and c.strip() and c.strip() not in explicit_spec_designable:
                    explicit_spec_designable.append(c.strip())

    param_binders = [c.strip() for c in re.split(r"[,;\s]+", clean.get("binder_chain", "").strip()) if c.strip()]
    lock_receptor = clean.get("lock_receptor_chains", "true") == "true"
    allow_single = clean.get("allow_single_chain_redesign", "false") == "true"

    struct_chains = None
    if isinstance(struct_ref, str) and struct_ref not in prods:
        try:
            struct_chains = _quick_structure_chains(ctx.read_bytes(struct_ref))
        except Exception:
            struct_chains = None

    if struct_chains is not None:
        if not struct_chains:
            raise ValueError("Structure input contains zero polymer chains")
        missing_targets = [c for c in protected_declared if c not in struct_chains]
        if missing_targets:
            raise ValueError(
                f"Protected target/receptor/scaffold chain(s) {missing_targets} declared in target_spec "
                f"are absent from structure chains {struct_chains}"
            )
        if param_binders:
            missing_b = [c for c in param_binders if c not in struct_chains]
            if missing_b:
                raise ValueError(f"Requested binder_chain {missing_b} absent from structure chains {struct_chains}")
            if explicit_spec_designable:
                spec_present = [c for c in explicit_spec_designable if c in struct_chains]
                if spec_present and set(param_binders) != set(spec_present):
                    raise ValueError(
                        f"Conflicting designable chain mapping: binder_chain={param_binders} disagrees with "
                        f"target_spec designable chains={spec_present}"
                    )
            designed = param_binders
        elif explicit_spec_designable:
            missing_b = [c for c in explicit_spec_designable if c not in struct_chains]
            if missing_b:
                raise ValueError(f"target_spec designable chain(s) {missing_b} absent from structure chains {struct_chains}")
            designed = explicit_spec_designable
        elif allow_single and len(struct_chains) == 1:
            designed = list(struct_chains)
        else:
            if len(struct_chains) > 1:
                raise ValueError(
                    f"missing_designable_chain_mapping: multi-chain structure has chains {struct_chains} and "
                    f"target_spec only declares protected chain(s) {protected_declared} without an explicit "
                    f"designable/binder chain. Supply binder_chain or target_spec designable chain role."
                )
            raise ValueError(
                f"missing_designable_chain_mapping: single-chain structure {struct_chains} has no declared "
                f"designable chain role (declare role='design'/'binder' or allow_single_chain_redesign='true')."
            )

        target_present = [c for c in protected_declared if c in struct_chains]
        overlap = sorted(set(designed) & set(target_present))
        if overlap and (lock_receptor or not allow_single):
            raise ValueError(
                f"designed chain(s) {overlap} overlap locked protected target/receptor chain(s) {target_present}"
            )
    else:
        # Even before upstream structure materializes: if protected chain(s) are declared and NO
        # designable chain or binder_chain or single-chain override exists, fail fast before dispatch.
        if protected_declared and not explicit_spec_designable and not param_binders and not allow_single:
            raise ValueError(
                f"missing_designable_chain_mapping: target_spec declares protected chain(s) {protected_declared} "
                f"without any designable/binder chain mapping or binder_chain parameter."
            )


def validate(ctx, capability, inputs, parameters, *, producers):
    if len(inputs) != 2:
        raise ValueError("Supply [structure, target_spec]")
    clean = _parameters(parameters)
    _check_chain_mapping_pre_dispatch(ctx, inputs[0], inputs[1], clean, producers=producers)


def bind(ctx, capability, refs, parameters):
    clean = _parameters(parameters)
    if len(refs) != 2:
        raise ValueError("Supply one complex backbone structure followed by one target_spec")
    _check_chain_mapping_pre_dispatch(ctx, refs[0], refs[1], clean)
    return {"structure": refs[0], "target_spec": refs[1]}, clean


def project(content):
    if not isinstance(content, dict) or not str(content.get("schema", "")).startswith("gx.candidate_cohort/"):
        return content
    candidates = content.get("candidates", [])
    return {
        "schema": content["schema"],
        "cohort_id": content.get("cohort_id"),
        "target_id": content.get("target_id"),
        "produced_by": content.get("produced_by"),
        "receptor_immutability": content.get("receptor_immutability"),
        "denominators": content.get("denominators"),
        "candidate_ids": [c.get("candidate_id") for c in candidates],
        "sequences": [c.get("sequence") for c in candidates],
        "read_full_cohort_with": "gx_read_artifact",
        "limitations": content.get("limitations"),
    }


def describe(capability):
    if capability != METHOD:
        raise ValueError(f"Unknown capability {capability!r}")
    return {"required_governed_roles": list(REQUIRED_GOVERNED_ROLES)}


def register(ctx):
    ctx.capabilities.add_manifest("methods/mpnn-sequence-design.json")
    ctx.goal_methods.register(METHOD, describe=describe, validate=validate, bind=bind, project=project)
