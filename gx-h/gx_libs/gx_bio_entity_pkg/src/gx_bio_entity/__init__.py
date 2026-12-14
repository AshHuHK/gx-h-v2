"""gx_bio_entity — Standalone Gemmi 0.7.5 + NumPy structural-biology entity foundation.

Single source of truth for molecular instances (polymer subchains, individual ligands,
solvent separation), TargetSpec bound-entity selection, tri-state chemical identity
reconciliation, water-clean interface geometry, AF3/Protenix handoff serialization,
MSA/template SHA-256 disambiguation, cohort v4 emission, and tri-state lineage orthogonality.

Legacy `gx_libs/gx_struct_math` remains 100% byte-frozen for archived historical runs.
"""
from __future__ import annotations

VERSION = "1.0.0"
OPERATOR_VERSION = "gx.bio_entity/1.0.0"

from .bundle import EntityBundle, MolecularInstance, parse_structure
from .select import (
    BoundEntity,
    BoundSelection,
    LocalCCDLookup,
    reconcile_entity_identity,
    select_bound_entities,
)
from .geometry import check_receptor_conservation, compute_interface_metrics
from .handoff import (
    index_af3_search,
    lookup_msa_template,
    serialize_af3_request,
    serialize_protenix_request,
)
from .cohort import build_cohort_v4, publish_top_candidate_bundle
from .facade import prepare_target_inputs, reconcile_and_handoff
from .lineage import (
    append_lineage_chain,
    architecture_ecosystem,
    check_orthogonality,
    generator_families_in_lineage,
    has_unknown_generator_in_lineage,
    infer_architecture_family,
    is_non_orthogonal_status,
)

__all__ = [
    "VERSION",
    "OPERATOR_VERSION",
    "MolecularInstance",
    "EntityBundle",
    "parse_structure",
    "BoundEntity",
    "BoundSelection",
    "LocalCCDLookup",
    "reconcile_entity_identity",
    "select_bound_entities",
    "compute_interface_metrics",
    "check_receptor_conservation",
    "index_af3_search",
    "lookup_msa_template",
    "serialize_af3_request",
    "serialize_protenix_request",
    "build_cohort_v4",
    "publish_top_candidate_bundle",
    "prepare_target_inputs",
    "reconcile_and_handoff",
    "append_lineage_chain",
    "architecture_ecosystem",
    "infer_architecture_family",
    "generator_families_in_lineage",
    "has_unknown_generator_in_lineage",
    "is_non_orthogonal_status",
    "check_orthogonality",
]
