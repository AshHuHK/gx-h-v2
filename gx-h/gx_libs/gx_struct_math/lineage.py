"""Append-only scientific lineage chain (`lineage_chain`) and architecture orthogonality.

Invariant:
- Sequence design (MPNN), relaxation/threading bridges (Rosetta), and Stage-1 filters
  ONLY append their own package/script/job digest entry; they NEVER overwrite or erase
  upstream generative model family ancestors (fixes 7ZKR F6 where ColabDesign -> Rosetta
  -> AF2 dropped the `alphafold2` ancestor and falsely claimed cross-architecture orthogonality).
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence


def compare_declared_sequence(declared: str | None, observed: str | None, *, cyclic: bool = False) -> str:
    """Compare a bound parent's sequence to a consumer request. A ring rotation identifies the
    same sequence but does not establish a residue-to-coordinate correspondence for a pose."""
    if not declared or not observed:
        return "UNASSESSED"
    if declared == observed:
        return "MATCH"
    if cyclic and len(declared) == len(observed) and observed in declared + declared:
        return "MATCH_CYCLIC_ROTATION"
    return "MISMATCH"


# Canonical architecture family mapping across all GX generative & folding methods
_CAPABILITY_FAMILY_MAP: tuple[tuple[str, str, str], ...] = (
    # (substring in capability/model_name, architecture_family, stage_role)
    ("colabdesign", "alphafold2", "generation"),
    ("af2-macrocycle", "alphafold2", "stage2"),
    ("colabfold-af2", "alphafold2", "stage2"),
    ("alphafold2", "alphafold2", "stage2"),
    ("af3-macrocycle", "alphafold3", "stage2"),
    ("af3-fold", "alphafold3", "stage2"),
    ("alphafold3", "alphafold3", "stage2"),
    ("boltz2", "boltz2", "stage2"),
    ("boltz-2", "boltz2", "stage2"),
    ("boltzgen", "boltzgen", "generation"),
    ("protenix-20250630", "protenix", "stage2"),
    ("protenix", "protenix", "stage2"),
    ("rfd4", "rfd4", "generation"),
    ("rfpeptides", "rfpeptides", "generation"),
    ("bindcraft", "alphafold2", "generation"),
    ("apnovo", "apnovo", "generation"),
    ("mpnn", "proteinmpnn", "sequence_design"),
    ("rosetta-macrocycle-bridge", "rosetta", "bridge"),
    ("rosetta-interface", "rosetta", "biophysics"),
    ("macrocycle-stage1-filter", "gx_stage1", "stage1"),
)


def infer_architecture_family(
    capability: str | None = None,
    model_identity: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    """Return `(architecture_family, stage_role)` from capability name or model_identity."""
    if isinstance(model_identity, Mapping):
        explicit = model_identity.get("architecture_family") or model_identity.get("model_family")
        if isinstance(explicit, str) and explicit.strip():
            fam = explicit.strip().lower()
            cap_low = str(capability or "").lower()
            for token, mapped_fam, role in _CAPABILITY_FAMILY_MAP:
                if token in cap_low:
                    return fam, role
            return fam, str(model_identity.get("stage_role") or "unknown")
    probe = " ".join(
        str(x or "")
        for x in (
            capability,
            (model_identity or {}).get("name") if isinstance(model_identity, Mapping) else "",
            (model_identity or {}).get("model_name") if isinstance(model_identity, Mapping) else "",
            (model_identity or {}).get("architecture") if isinstance(model_identity, Mapping) else "",
        )
    ).lower()
    for token, fam, role in _CAPABILITY_FAMILY_MAP:
        if token in probe:
            return fam, role
    return "unknown", "unknown"


def extract_lineage_chain(doc_or_candidate: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Extract an existing lineage_chain list from a candidate or cohort document."""
    if not isinstance(doc_or_candidate, Mapping):
        return []
    chain = doc_or_candidate.get("lineage_chain")
    if isinstance(chain, list) and chain:
        return [dict(item) for item in chain if isinstance(item, Mapping)]
    # Check nested evaluation_lineage
    eval_lin = doc_or_candidate.get("evaluation_lineage")
    if isinstance(eval_lin, Mapping) and isinstance(eval_lin.get("lineage_chain"), list):
        return [dict(item) for item in eval_lin["lineage_chain"] if isinstance(item, Mapping)]
    # Fallback: synthesize single entry from produced_by if legacy cohort
    produced_by = doc_or_candidate.get("produced_by")
    if isinstance(produced_by, Mapping):
        cap = str(produced_by.get("capability") or "")
        ver = str(produced_by.get("capability_version") or produced_by.get("version") or "")
        full_cap = f"{cap}@{ver}" if cap and ver and "@" not in cap else cap
        model_id = produced_by.get("model_identity") if isinstance(produced_by.get("model_identity"), Mapping) else {}
        fam, role = infer_architecture_family(full_cap, model_id)
        if full_cap or fam != "unknown":
            return [{
                "step_index": 0,
                "stage_role": role,
                "capability": full_cap,
                "architecture_family": fam,
                "package_id": produced_by.get("package_id"),
                "package_version": produced_by.get("package_version"),
                "script_sha256": produced_by.get("script_sha256"),
                "weights_sha256": produced_by.get("weights_sha256"),
                "job_id": produced_by.get("job_id"),
            }]
    return []


def append_lineage_chain(
    parent_chain_or_doc: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None,
    step_entry: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Append a new step entry to an existing lineage chain WITHOUT mutating or dropping ancestors."""
    if isinstance(parent_chain_or_doc, Mapping):
        base = extract_lineage_chain(parent_chain_or_doc)
    elif isinstance(parent_chain_or_doc, Sequence) and not isinstance(parent_chain_or_doc, (str, bytes)):
        base = [dict(item) for item in parent_chain_or_doc if isinstance(item, Mapping)]
    else:
        base = []

    entry = dict(step_entry)
    cap = str(entry.get("capability") or "")
    model_id = entry.get("model_identity") if isinstance(entry.get("model_identity"), Mapping) else None
    inferred_fam, inferred_role = infer_architecture_family(cap, model_id)
    if not entry.get("architecture_family"):
        entry["architecture_family"] = inferred_fam
    if not entry.get("stage_role"):
        entry["stage_role"] = inferred_role
    entry["step_index"] = len(base)
    return [*base, entry]


def generator_families_in_lineage(lineage_chain: Sequence[Mapping[str, Any]]) -> list[str]:
    """Return ordered unique architecture families from all generative ancestors in the lineage chain."""
    seen: list[str] = []
    for step in lineage_chain:
        role = str(step.get("stage_role") or "")
        fam = str(step.get("architecture_family") or "").lower()
        if not fam or fam == "unknown":
            fam, role2 = infer_architecture_family(step.get("capability"), step)
            if not role:
                role = role2
        if role == "generation" and fam and fam != "unknown" and fam not in seen:
            seen.append(fam)
    return seen


def check_orthogonality(
    lineage_chain: Sequence[Mapping[str, Any]],
    *,
    evaluator_capability: str | None = None,
    evaluator_family: str | None = None,
) -> dict[str, Any]:
    """Check whether an evaluator is cross-architecture orthogonal to ALL generative ancestors."""
    eval_fam = (evaluator_family or "").strip().lower()
    if not eval_fam:
        eval_fam, _ = infer_architecture_family(evaluator_capability, None)
    gen_fams = generator_families_in_lineage(lineage_chain)
    same_family_ancestors = [f for f in gen_fams if f == eval_fam and eval_fam not in ("", "unknown")]
    if same_family_ancestors:
        status = "same_architecture_heldout_weights"
        orthogonal = False
        needs_independent = True
    elif not gen_fams:
        status = "unknown_generator_lineage"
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
