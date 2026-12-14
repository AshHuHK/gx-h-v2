"""Tri-state cross-architecture lineage orthogonality for structural biology evaluations.

Distinguishes three states cleanly:
  - False : confirmed related (same architecture family OR same ecosystem, e.g. boltz1/boltz2).
  - None  : insufficient provenance (missing/unknown evaluator family, empty generative lineage,
            or ANY generative ancestor whose architecture family is unknown).
  - True  : confirmed cross-architecture independent (non-empty fully known generative ancestors,
            confirmed evaluator family, disjoint in both family and ecosystem).
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

_HISTORICAL_METHODS: dict[str, tuple[str, str]] = {
    name: (family, role) for family, role, names in (
        ("alphafold2", "generation", (
            "colabdesign", "colabdesign-af2", "colabdesign_af2", "colabdesign-af2-design",
            "colabdesign-macrocycle", "colabdesign-macrocycle-design", "colabdesign-protein-design",
            "bindcraft", "bindcraft-binder-campaign",
        )),
        ("alphafold2", "stage2", (
            "alphafold2", "af2-macrocycle", "af2_macrocycle", "af2-macrocycle-cofold-eval",
            "macrocycle-af2-cofold-eval", "colabfold-af2-fold", "eval-macrocycle-af2-cyclic-refold",
        )),
        ("alphafold3", "stage2", ("alphafold3", "af3-fold", "af3-macrocycle-cofold-eval")),
        ("boltz2", "stage2", ("boltz2", "boltz-2", "boltz2-fold", "boltz2-cofold", "macrocycle-boltz2-cofold-eval")),
        ("boltzgen", "generation", ("boltzgen", "macrocycle-boltzgen", "macrocycle-boltzgen-generate")),
        ("protenix", "stage2", (
            "protenix", "protenix-fold", "protenix-20250630-fold", "protenix-20250630-fold-msa",
            "protenix-v2-fold", "protenix-v2-fold-msa", "protenix-macrocycle-cofold-eval",
            "protenix-20250630-macrocycle-cofold-eval",
        )),
        ("rfd4", "generation", ("rfd4", "rfd4-binder-design", "rfd4-macrocycle", "rfd4-macrocycle-design")),
        ("rfpeptides", "generation", ("rfpeptides", "rfpeptides-macrocycle-design")),
        ("apnovo", "generation", ("apnovo", "apnovo-motif-scaffold")),
        ("rfdpoly", "generation", ("rfdpoly", "rfdpoly-rna-aptamer-design")),
        ("boltz1", "generation", ("nacraft-aptamer-design", "nacraft-protein-design")),
        ("proteinmpnn", "sequence_design", ("mpnn", "mpnn-sequence-design", "macrocycle-mpnn-design")),
        ("rosetta", "bridge", ("rosetta-macrocycle-bridge",)),
        ("rosetta", "biophysics", ("rosetta-interface-filter",)),
        ("gx_stage1", "stage1", ("macrocycle-stage1-filter",)),
    ) for name in names
}

_FAMILY_ALIASES: dict[str, str] = {
    "alphafold2_cyclic_offset": "alphafold2",
    "colabdesign_af2_cyclic": "alphafold2",
    "af2": "alphafold2",
    "af3": "alphafold3",
    "boltz-1": "boltz1",
    "boltz_1": "boltz1",
    "boltz-2": "boltz2",
    "boltz_2": "boltz2",
    "protenix_v1": "protenix",
    "protenix_v2": "protenix",
    "protenix-v2": "protenix",
    "protenix-20250630": "protenix",
}

_ECOSYSTEM_GROUPS: dict[str, str] = {
    "boltz": "boltz",
    "boltz1": "boltz",
    "boltz2": "boltz",
    "boltzgen": "boltz",
    "protenix": "protenix",
    "protenix_v1": "protenix",
    "protenix_v2": "protenix",
}

_NON_ORTHOGONAL_STATUSES = frozenset({
    "same_architecture_heldout_weights",
    "same_ecosystem_related_architecture",
})


def _norm_family(raw: Any) -> str:
    fam = str(raw or "").strip().lower()
    if not fam or fam == "unknown":
        return "unknown"
    return _FAMILY_ALIASES.get(fam, fam)


def architecture_ecosystem(family: str | None) -> str:
    """Map an architecture family to its broader model ecosystem."""
    fam = _norm_family(family)
    if fam == "unknown":
        return "unknown"
    return _ECOSYSTEM_GROUPS.get(fam, fam)


def infer_architecture_family(
    capability: str | None = None,
    model_identity: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """Return `(architecture_family, stage_role)` honoring explicit declarations first."""
    identity = model_identity if isinstance(model_identity, Mapping) else {}
    cap_base = str(capability or identity.get("capability") or "").split("@", 1)[0].strip().lower()
    family, stage = _HISTORICAL_METHODS.get(cap_base, ("unknown", "unknown"))
    known_model = identity.get("model_name") or identity.get("method")
    if known_model and family == "unknown":
        family, stage = _HISTORICAL_METHODS.get(str(known_model).strip().lower(), (family, stage))
    declared = identity.get("architecture_family")
    if isinstance(declared, str) and declared.strip().lower() not in ("", "unknown"):
        family = _norm_family(declared)
    activity = identity.get("stage_role") or (identity.get("stage") if stage == "unknown" else None)
    stage_norm = {"evaluate": "stage2", "stage2_cofold": "stage2"}.get(str(activity or "").strip().lower(), activity or stage)
    return family, str(stage_norm or "unknown")


def generator_families_in_lineage(lineage_chain: Sequence[Mapping[str, Any]]) -> list[str]:
    """Return ordered unique known generative architecture families in a lineage chain."""
    seen: list[str] = []
    for step in lineage_chain or ():
        if not isinstance(step, Mapping):
            continue
        fam, role = infer_architecture_family(step.get("capability"), step)
        if role == "generation" and fam != "unknown" and fam not in seen:
            seen.append(fam)
    return seen


def has_unknown_generator_in_lineage(lineage_chain: Sequence[Mapping[str, Any]]) -> bool:
    """Return True if any generative ancestor step has missing/unknown architecture family."""
    for step in lineage_chain or ():
        if not isinstance(step, Mapping):
            continue
        fam, role = infer_architecture_family(step.get("capability"), step)
        if role == "generation" and fam == "unknown":
            return True
    return False


def is_non_orthogonal_status(record_or_status: Mapping[str, Any] | str | None) -> bool:
    """True iff a record/status proves confirmed non-orthogonality (False or related status)."""
    if isinstance(record_or_status, Mapping):
        if record_or_status.get("is_cross_architecture_orthogonal") is False:
            return True
        status = str(record_or_status.get("orthogonality_status") or "").strip().lower()
        return status in _NON_ORTHOGONAL_STATUSES
    return str(record_or_status or "").strip().lower() in _NON_ORTHOGONAL_STATUSES


def check_orthogonality(
    lineage_chain: Sequence[Mapping[str, Any]],
    *,
    evaluator_capability: str | None = None,
    evaluator_family: str | None = None,
) -> dict[str, Any]:
    """Tri-state orthogonality check preserving the exact historical 7-key output contract."""
    eval_fam, _ = infer_architecture_family(evaluator_capability, {"architecture_family": evaluator_family})
    eval_eco = architecture_ecosystem(eval_fam)
    gen_fams = generator_families_in_lineage(lineage_chain)
    has_unknown_gen = has_unknown_generator_in_lineage(lineage_chain)
    same_family_ancestors = [f for f in gen_fams if f == eval_fam and eval_fam not in ("", "unknown")]
    same_ecosystem_ancestors = [
        f for f in gen_fams
        if f != eval_fam and eval_eco != "unknown" and architecture_ecosystem(f) == eval_eco
    ]

    if same_family_ancestors:
        status = "same_architecture_heldout_weights"
        orthogonal = False
        needs_independent = True
    elif same_ecosystem_ancestors:
        status = "same_ecosystem_related_architecture"
        orthogonal = False
        needs_independent = True
    elif has_unknown_gen or not gen_fams:
        status = "unknown_generator_lineage"
        orthogonal = None
        needs_independent = True
    elif not eval_fam or eval_fam == "unknown":
        status = "unknown_evaluator_lineage"
        orthogonal = None
        needs_independent = True
    else:
        status = "cross_architecture_orthogonal"
        orthogonal = True
        needs_independent = False

    return {
        "evaluator_family": eval_fam or "unknown",
        "generator_families": gen_fams,
        "same_family_ancestors": same_family_ancestors,
        "orthogonality_status": status,
        "is_cross_architecture_orthogonal": orthogonal,
        "requires_additional_independent_family": needs_independent,
        "lineage_depth": len(lineage_chain),
    }


def append_lineage_chain(
    parent_chain_or_doc: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    step_entry: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Append one immutable provenance step to an existing lineage chain."""
    if isinstance(parent_chain_or_doc, Mapping):
        raw = parent_chain_or_doc.get("lineage_chain")
        base = [dict(item) for item in raw if isinstance(item, Mapping)] if isinstance(raw, Sequence) else []
    elif isinstance(parent_chain_or_doc, Sequence) and not isinstance(parent_chain_or_doc, (str, bytes)):
        base = [dict(item) for item in parent_chain_or_doc if isinstance(item, Mapping)]
    else:
        base = []
    entry = dict(step_entry)
    cap = str(entry.get("capability") or "")
    mid = entry.get("model_identity") if isinstance(entry.get("model_identity"), Mapping) else entry
    fam, role = infer_architecture_family(cap, mid)
    if not entry.get("architecture_family"):
        entry["architecture_family"] = fam
    if not entry.get("stage_role"):
        entry["stage_role"] = role
    entry["step_index"] = len(base)
    return [*base, entry]
