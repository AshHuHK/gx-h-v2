"""Generic tri-state cross-architecture lineage orthogonality for formal evidence closeout.

Lives in `gx_core/p0/` as domain-neutral evidence governance so frozen `gx_libs/gx_struct_math/`
stays 100% byte-unchanged while closeout & adjudication cleanly distinguish:
  - False : confirmed related (same architecture family OR same model ecosystem).
  - None  : insufficient provenance (unknown evaluator, missing lineage, or unknown generator).
  - True  : confirmed cross-architecture independent (non-empty fully known generative ancestors,
            confirmed evaluator family, disjoint in both family and ecosystem).

Preserves the exact historical 7-key output contract for byte-identical archive reconstruction.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

# Historical-only fallback for pre-Step-4 archived runs whose records omit explicit
# `model_identity.architecture_family` / `model_identity.ecosystem_group`. Never add new
# model names here: new plugins declare their own family and optional ecosystem_group.
try:
    from gx_libs.gx_struct_math import infer_architecture_family as _legacy_infer_family
except Exception:  # pragma: no cover
    _legacy_infer_family = None

_HISTORICAL_FAMILY_ALIASES: dict[str, str] = {
    "alphafold2_cyclic_offset": "alphafold2",
    "colabdesign_af2_cyclic": "alphafold2",
    "boltz-1": "boltz1",
    "boltz_1": "boltz1",
    "boltz-2": "boltz2",
    "boltz_2": "boltz2",
    "protenix_v1": "protenix",
    "protenix_v2": "protenix",
    "protenix-v2": "protenix",
    "protenix-20250630": "protenix",
}

_HISTORICAL_ECOSYSTEM_GROUPS: dict[str, str] = {
    "boltz": "boltz",
    "boltz1": "boltz",
    "boltz2": "boltz",
    "boltzgen": "boltz",
    "protenix": "protenix",
}

_NON_ORTHOGONAL_STATUSES = frozenset({
    "same_architecture_heldout_weights",
    "same_ecosystem_related_architecture",
})


def _norm_family(raw: Any) -> str:
    fam = str(raw or "").strip().lower()
    if not fam or fam == "unknown":
        return "unknown"
    return _HISTORICAL_FAMILY_ALIASES.get(fam, fam)


def architecture_ecosystem(family: str | None, *, declared_ecosystem: str | None = None) -> str:
    if isinstance(declared_ecosystem, str) and declared_ecosystem.strip().lower() not in ("", "unknown"):
        return declared_ecosystem.strip().lower()
    fam = _norm_family(family)
    if fam == "unknown":
        return "unknown"
    return _HISTORICAL_ECOSYSTEM_GROUPS.get(fam, fam)


def infer_architecture_family(
    capability: str | None = None,
    model_identity: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    identity = model_identity if isinstance(model_identity, Mapping) else {}
    declared = identity.get("architecture_family")
    has_declared_family = isinstance(declared, str) and declared.strip().lower() not in ("", "unknown")
    declared_role = identity.get("stage_role")
    has_declared_role = isinstance(declared_role, str) and bool(declared_role.strip())
    family, stage = ("unknown", "unknown")
    if (not has_declared_family or not has_declared_role) and _legacy_infer_family is not None:
        family, stage = _legacy_infer_family(capability, identity)
    family = _norm_family(declared) if has_declared_family else _norm_family(family)
    activity = declared_role if has_declared_role else (identity.get("stage") if stage == "unknown" else None)
    if isinstance(activity, str) and activity.strip():
        stage = {"evaluate": "stage2", "stage2_cofold": "stage2"}.get(activity.strip().lower(), activity.strip().lower())
    return family, str(stage or "unknown")


def generator_families_in_lineage(lineage_chain: Sequence[Mapping[str, Any]]) -> list[str]:
    seen: list[str] = []
    for step in lineage_chain or ():
        if not isinstance(step, Mapping):
            continue
        fam, role = infer_architecture_family(step.get("capability"), step)
        if role == "generation" and fam and fam != "unknown" and fam not in seen:
            seen.append(fam)
    return seen


def has_unknown_generator_in_lineage(lineage_chain: Sequence[Mapping[str, Any]]) -> bool:
    for step in lineage_chain or ():
        if not isinstance(step, Mapping):
            continue
        fam, role = infer_architecture_family(step.get("capability"), step)
        if role == "generation" and (not fam or fam == "unknown"):
            return True
    return False


def is_non_orthogonal_status(record_or_status: Mapping[str, Any] | str | None) -> bool:
    if isinstance(record_or_status, Mapping):
        if record_or_status.get("is_cross_architecture_orthogonal") is False:
            return True
        status = str(record_or_status.get("orthogonality_status") or "").strip().lower()
        return status in _NON_ORTHOGONAL_STATUSES
    return str(record_or_status or "").strip().lower() in _NON_ORTHOGONAL_STATUSES


def check_orthogonality(
    lineage_chain: Sequence[Mapping[str, Any]] | None,
    *,
    evaluator_capability: str | None = None,
    evaluator_family: str | None = None,
    evaluator_ecosystem: str | None = None,
) -> dict[str, Any]:
    chain = lineage_chain or ()
    eval_fam, _ = infer_architecture_family(evaluator_capability, {"architecture_family": evaluator_family})
    eval_eco = architecture_ecosystem(eval_fam, declared_ecosystem=evaluator_ecosystem)
    gen_fams = generator_families_in_lineage(chain)
    has_unknown_gen = has_unknown_generator_in_lineage(chain)
    gen_ecos: dict[str, str] = {}
    for step in chain:
        if not isinstance(step, Mapping):
            continue
        sfam, srole = infer_architecture_family(step.get("capability"), step)
        if srole == "generation" and sfam and sfam != "unknown":
            gen_ecos.setdefault(sfam, architecture_ecosystem(sfam, declared_ecosystem=step.get("ecosystem_group")))
    same_family_ancestors = [f for f in gen_fams if f == eval_fam and eval_fam not in ("", "unknown")]
    same_ecosystem_ancestors = [
        f for f in gen_fams
        if f != eval_fam and eval_eco != "unknown" and gen_ecos.get(f, architecture_ecosystem(f)) == eval_eco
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
        "lineage_depth": len(chain),
    }
