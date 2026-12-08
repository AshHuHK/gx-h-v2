"""Whether an artifact is a molecular evaluation cohort, as the evidence closeout has always inferred it.

Moved verbatim out of the closeout. The inference was not replaced: kinds, schema prefixes, capability-name
tokens, verdict tokens, lineage keys and measurement keys still decide, exactly as before. The declared
replacement is the producer's method family from its registered manifest, which not every job row has yet.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

_MOLECULAR_COHORT_KINDS = frozenset({
    "gx_candidate_cohort",
    "candidate_cohort",
    "ec4_developability_report",
})
_MOLECULAR_SCHEMA_PREFIXES = (
    "gx.macrocycle",
    "gx.eval_card",
    "gx.candidate_cohort",
    "gx.ec4",
    "gx.target_spec",
    "gx.evaluation_criteria",
)
_MOLECULAR_CAP_TOKENS = (
    "macrocycle",
    "protenix",
    "af2",
    "af3",
    "boltz",
    "rfpeptides",
    "highfold",
    "bindcraft",
    "cofold",
    "refold",
    "developability",
    "stage1-filter",
    "eval-macrocycle",
    "ligandmpnn",
    "proteinmpnn",
    "rfd",
)
_LITERATURE_CAP_OR_DOMAIN_TOKENS = (
    "literature",
    "pubmed",
    "europepmc",
    "scholar",
    "citation",
    "survey",
    "review",
    "search",
    "web_fetch",
    "web-fetch",
)
_MOLECULAR_MEASUREMENT_KEYS = frozenset({
    "iptm",
    "ptm",
    "plddt",
    "pae",
    "min_pae",
    "interface_pae",
    "rmsd",
    "ligand_rmsd",
    "pose_rmsd",
    "hotspot_contact_count",
    "hotspot_contacts",
    "cyclization_bond_length_angstrom",
    "bond_length",
    "ddg",
    "dg_separated",
    "sasa",
    "sc_value",
    "kd",
    "ic50",
    "ki",
    "dockq",
    "clash_count",
})


_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_MOLECULAR_VERDICT_TOKENS = (
    "pose", "rmsd", "hotspot", "bond", "clash", "ec4", "interface", "cycliz",
    "developability", "orthogonal", "criteria", "receptor", "ligand", "peptide",
    "macrocycle", "iptm", "plddt", "pae", "sasa", "ddg",
)
_MOLECULAR_LINEAGE_KEYS = frozenset({
    "chemistry", "target_spec_sha256", "criteria_sha256", "evaluation_criteria_sha256",
    "conformer_structure_sha256", "annotated_structure_sha256", "raw_structure_sha256",
    "reference_structure_sha256", "input_structure_sha256", "parent_cohort_artifact_ref",
})


def is_hex64(val: Any) -> bool:
    return isinstance(val, str) and bool(_HEX64_RE.match(val.strip()))


def is_molecular_cohort_artifact(kind: str | None, cap_id: str | None, doc: Mapping[str, Any]) -> bool:
    """Return True only when an artifact with `candidates` is a genuine molecular/macrocycle evaluation cohort.

    Protects ordinary literature reports or non-molecular summaries whose JSON happens to contain generic
    keys like `target_id` and `candidates` from being misclassified as macrocycle promotion cohorts or
    injected with EC4 / wet-lab Kd / '0 candidates promotable' rewrites.
    """
    kind_l = str(kind or "").strip().lower()
    cap_l = str(cap_id or "").strip().lower()
    schema_l = str(doc.get("schema") or "").strip().lower()
    if kind_l in _MOLECULAR_COHORT_KINDS:
        return True
    if any(schema_l.startswith(pfx) for pfx in _MOLECULAR_SCHEMA_PREFIXES):
        return True
    domain_hint = " ".join(
        str(doc.get(k) or "").strip().lower()
        for k in ("domain", "report_type", "artifact_type", "study_type", "kind")
    )
    if any(tok in domain_hint for tok in _LITERATURE_CAP_OR_DOMAIN_TOKENS):
        return False
    if any(tok in cap_l for tok in _LITERATURE_CAP_OR_DOMAIN_TOKENS):
        return False
    if any(tok in cap_l for tok in _MOLECULAR_CAP_TOKENS):
        return True
    if is_hex64(doc.get("target_spec_sha256")) or is_hex64(doc.get("evaluation_criteria_sha256")):
        return True

    cands = doc.get("candidates")
    if not isinstance(cands, list) or not cands:
        return False
    for cand in cands:
        if not isinstance(cand, Mapping):
            continue
        verdicts = cand.get("verdicts")
        if isinstance(verdicts, Mapping) and verdicts:
            v_keys = " ".join(str(k).lower() for k in verdicts.keys())
            if any(tok in v_keys for tok in _MOLECULAR_VERDICT_TOKENS):
                return True
        lineage = cand.get("evaluation_lineage")
        if isinstance(lineage, Mapping) and (set(lineage.keys()) & _MOLECULAR_LINEAGE_KEYS):
            return True
        raw_m = cand.get("raw_measurements")
        if isinstance(raw_m, Mapping) and raw_m:
            lower_keys = {str(k).strip().lower() for k in raw_m}
            if lower_keys & _MOLECULAR_MEASUREMENT_KEYS or any(
                any(tok in k for tok in ("rmsd", "iptm", "plddt", "pae", "hotspot", "bond", "clash", "sasa", "ddg"))
                for k in lower_keys
            ):
                return True
    return False
