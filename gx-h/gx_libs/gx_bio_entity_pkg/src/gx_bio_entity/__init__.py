"""gx_bio_entity — Standalone Gemmi 0.7.5 + NumPy unified structural-biology foundation.

Single upper-level source of truth for ALL biological modalities in GX (proteins, RNA/DNA,
small-molecule ligands, macrocycles with covalent closure, D-AA / non-canonical monomers):
  - Gemmi-native molecular instances, subchains, covalent connections, and ResidueKind chemistry
  - TargetSpec bound-entity selection and tri-state chemical identity reconciliation
  - Covalent closure (head-to-tail amide / disulfide / lactam / isopeptide / thioether) & L/D chirality
  - Duval cyclic canonicalization & `gx.entity_digest/2` (strictly distinct from file-byte `structure_sha256`)
  - Structured `gemmi.cif` dehydrated `userCCD` generation (zero regex CIF hacks)
  - Water-clean interface geometry & proper Kabsch receptor-aligned RMSD
  - Multi-backend handoff serialization (AF3 / Protenix / Boltz-2 / AF2) & MSA SHA-256 disambiguation
  - Strict `gx.candidate_cohort/4` emission & tri-state lineage orthogonality

Legacy `gx_libs/gx_struct_math` remains 100% byte-frozen for archived historical runs ONLY.
"""
from __future__ import annotations

VERSION = "1.2.0"
OPERATOR_VERSION = "gx.bio_entity/1.0.0"
UNIFIED_API_VERSION = "2.0.0"

from .bundle import CovalentConnection, EntityBundle, MolecularInstance, ResidueDetail, parse_structure, parse_structure_bytes
from .ccd_chem import build_dehydrated_ccd_block
from .select import (
    BoundEntity,
    BoundSelection,
    LocalCCDLookup,
    reconcile_entity_identity,
    select_bound_entities,
)
from .topology import (
    CovalentLinkSpec,
    DEFAULT_AMIDE_ANGLE_RANGE_DEG,
    DEFAULT_BOND_RANGES_ANGSTROM,
    DEFAULT_MIN_ABS_CHIRAL_VOLUME,
    ENTITY_DIGEST_VERSION,
    KNOWN_CYCLIC_CHEMISTRIES,
    canonical_cyclic_key,
    canonical_cyclic_tokens,
    check_chirality,
    check_closure,
    compute_member_entity_digest,
    duval_least_rotation,
)
from .geometry import (
    check_backbone_continuity,
    check_receptor_conservation,
    compute_all_atom_geometry,
    compute_interface_metrics,
    compute_receptor_aligned_rmsd,
    compute_steric_clashes,
    kabsch_align,
)
from .handoff import (
    index_af3_search,
    load_af3_search_json,
    lookup_msa_template,
    serialize_af2_request,
    serialize_af3_request,
    serialize_boltz2_request,
    serialize_handoff,
    serialize_protenix_request,
)
from .target_spec import (
    AA3_TO_1,
    extract_structure_chain_sequences,
    extract_structure_polymer_sequences,
    resolve_target_spec_v2,
)
from .cohort import (
    build_cohort_v4,
    compute_multichain_entity_key,
    normalize_eval_role_family,
    publish_top_candidate_bundle,
    resolve_cohort_member_chain_mapping,
)
from .facade import (
    assess_complex,
    extract_chemistry_and_thresholds,
    prepare_target_inputs,
    reconcile_and_handoff,
)
from .parts import (
    assess_refolded_complex,
    format_assessment_payloads,
    normalize_cohort_candidates,
    prepare_design_target,
    resolve_assessment_inputs,
)
from .lineage import (
    append_lineage_chain,
    architecture_ecosystem,
    check_orthogonality,
    generator_families_in_lineage,
    has_unknown_generator_in_lineage,
    infer_architecture_family,
    is_non_orthogonal_status,
)
from .deposited_mmcif import (
    ALTLOC_POLICY,
    DEPOSITED_VIEW_SCHEMA,
    DepositedChain,
    DepositedConnection,
    DepositedConnectionPartner,
    DepositedEntryView,
    DepositedPosition,
    FieldValue,
    SkippedRecord,
    SourceLocation,
    load_deposited_mmcif,
    runtime_observation_payload,
)

__all__ = [
    "VERSION",
    "OPERATOR_VERSION",
    "UNIFIED_API_VERSION",
    "ENTITY_DIGEST_VERSION",
    "CovalentConnection",
    "ResidueDetail",
    "MolecularInstance",
    "EntityBundle",
    "parse_structure",
    "parse_structure_bytes",
    "build_dehydrated_ccd_block",
    "BoundEntity",
    "BoundSelection",
    "LocalCCDLookup",
    "reconcile_entity_identity",
    "select_bound_entities",
    "CovalentLinkSpec",
    "DEFAULT_BOND_RANGES_ANGSTROM",
    "DEFAULT_AMIDE_ANGLE_RANGE_DEG",
    "DEFAULT_MIN_ABS_CHIRAL_VOLUME",
    "KNOWN_CYCLIC_CHEMISTRIES",
    "check_closure",
    "check_chirality",
    "duval_least_rotation",
    "canonical_cyclic_tokens",
    "canonical_cyclic_key",
    "compute_member_entity_digest",
    "kabsch_align",
    "compute_receptor_aligned_rmsd",
    "compute_all_atom_geometry",
    "compute_interface_metrics",
    "check_receptor_conservation",
    "check_backbone_continuity",
    "compute_steric_clashes",
    "AA3_TO_1",
    "extract_structure_chain_sequences",
    "extract_structure_polymer_sequences",
    "resolve_target_spec_v2",
    "index_af3_search",
    "load_af3_search_json",
    "lookup_msa_template",
    "serialize_af3_request",
    "serialize_protenix_request",
    "serialize_boltz2_request",
    "serialize_af2_request",
    "serialize_handoff",
    "build_cohort_v4",
    "compute_multichain_entity_key",
    "normalize_eval_role_family",
    "resolve_cohort_member_chain_mapping",
    "publish_top_candidate_bundle",
    "assess_complex",
    "extract_chemistry_and_thresholds",
    "prepare_target_inputs",
    "reconcile_and_handoff",
    "prepare_design_target",
    "resolve_assessment_inputs",
    "assess_refolded_complex",
    "format_assessment_payloads",
    "normalize_cohort_candidates",
    "append_lineage_chain",
    "architecture_ecosystem",
    "infer_architecture_family",
    "generator_families_in_lineage",
    "has_unknown_generator_in_lineage",
    "is_non_orthogonal_status",
    "check_orthogonality",
    "DEPOSITED_VIEW_SCHEMA",
    "ALTLOC_POLICY",
    "SourceLocation",
    "FieldValue",
    "SkippedRecord",
    "DepositedPosition",
    "DepositedChain",
    "DepositedConnectionPartner",
    "DepositedConnection",
    "DepositedEntryView",
    "load_deposited_mmcif",
    "runtime_observation_payload",
]
