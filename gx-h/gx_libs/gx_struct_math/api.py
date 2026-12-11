"""Public API and registered formal geometry operators for `gx_struct_math`."""
from __future__ import annotations

from typing import Any, Callable, Mapping

from .geometry import (
    _angle_deg as angle_degrees,
    check_chirality,
    check_clashes_and_hotspots,
    check_receptor_conservation,
    check_specified_closure,
    signed_tetrahedral_volume,
)
from .kabsch import (
    apply_rigid_transform,
    direct_rmsd,
    kabsch_align_proper,
    mat3_det,
    receptor_aligned_ligand_rmsd,
)
from .lineage import (
    append_lineage_chain,
    check_orthogonality,
    compare_declared_sequence,
    extract_lineage_chain,
    generator_families_in_lineage,
    infer_architecture_family,
)
from .parser import (
    ALL_AA_3TO1,
    BACKBONE_ATOMS,
    CANONICAL_NUCLEOBASE_HEAVY,
    D_AA_3TO1,
    L_AA_3TO1,
    NUCLEIC_BACKBONE_ATOMS,
    NUCLEIC_LEAVING_ATOMS,
    NUCLEIC_PHOSPHATE_ATOMS,
    NUCLEIC_SUGAR_BACKBONE_ATOMS,
    AtomRecord,
    ChainRecord,
    ParsedStructure,
    ResidueRecord,
    StructConnRecord,
    ccd_component_parent,
    ccd_polymer_heavy_atoms,
    parse_mmcif_text,
    parse_pdb_text,
    parse_structure_file,
    parse_structure_text,
    resolve_chain_roles,
    target_chain_roles,
)
from .handoff_prep import (
    CanonicalModelInput,
    ProjectedSite,
    build_handoff_chain_list,
    project_chain_for_canonical_model,
    restore_designed_complex_pdb,
    serialize_af3_request,
    serialize_protenix_request,
)
from .residue_resolver import (
    ChainAlignmentResult,
    ResidueMappingEntry,
    TargetChainMap,
    TargetResidue,
    aa_compatible,
    build_target_chain_map,
    comp_to_one_letter,
    map_target_to_observed_chain,
    normalize_ins_code,
    parse_residue_token,
    resolve_hotspots_on_chain,
    resolve_hotspots_on_structure,
)

OPERATOR_VERSION = "gx_struct_math/1.1.0"


def _op_receptor_aligned_ligand_rmsd(
    input_path: str,
    reference_path: str,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    s_ref = parse_structure_file(reference_path)
    s_inp = parse_structure_file(input_path)
    return receptor_aligned_ligand_rmsd(
        s_ref,
        s_inp,
        receptor_chain_a=params.get("receptor_chain_ref") or params.get("receptor_chain") or "A",
        receptor_chain_b=params.get("receptor_chain_pred") or params.get("receptor_chain") or "A",
        ligand_chain_a=str(params.get("ligand_chain_ref") or params.get("ligand_chain") or "B"),
        ligand_chain_b=str(params.get("ligand_chain_pred") or params.get("ligand_chain") or "B"),
        crosswalk=params.get("crosswalk"),
        ligand_atoms=tuple(params.get("ligand_atoms") or ("CA",)),
        require_identical_ligand_sequence=bool(params.get("require_identical_ligand_sequence", True)),
        expected_ligand_sequence=params.get("expected_ligand_sequence"),
    )


def _op_chirality_audit(
    input_path: str,
    reference_path: str | None,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    s_inp = parse_structure_file(input_path)
    lig_ch = s_inp.chain(str(params.get("ligand_chain") or "B"))
    if lig_ch is None:
        raise ValueError(f"Ligand chain {params.get('ligand_chain')!r} not found")
    ref_ch = None
    if reference_path:
        s_ref = parse_structure_file(reference_path)
        ref_ch = s_ref.chain(str(params.get("ligand_chain_ref") or params.get("ligand_chain") or "B"))
    return check_chirality(
        lig_ch,
        ref_chain=ref_ch,
        declared_chiralities=params.get("declared_chiralities"),
        altloc=params.get("altloc") or "",
        reference_altloc=params.get("reference_altloc") or "",
    )


def _op_specified_closure(
    input_path: str,
    reference_path: str | None,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    del reference_path
    s_inp = parse_structure_file(input_path)
    rng = params.get("bond_range_angstrom")
    bond_range = (float(rng[0]), float(rng[1])) if isinstance(rng, (list, tuple)) and len(rng) == 2 else None
    return check_specified_closure(
        s_inp,
        str(params.get("ligand_chain") or "B"),
        chemistry=str(params.get("chemistry") or "head_to_tail_amide"),
        endpoint_a=params.get("endpoint_a"),
        endpoint_b=params.get("endpoint_b"),
        bond_range_angstrom=bond_range,
        require_struct_conn=bool(params.get("require_struct_conn", True)),
        model_id=params.get("model", params.get("model_id")),
    )


def _op_clashes_and_hotspots(
    input_path: str,
    reference_path: str | None,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    del reference_path
    s_inp = parse_structure_file(input_path)
    return check_clashes_and_hotspots(
        s_inp,
        resolved_measurement=True,
        ligand_chain_id=str(params.get("ligand_chain") or "B"),
        receptor_chain_id=params.get("receptor_chain"),
        receptor_chain_ids=params.get("receptor_chains") or (),
        hotspots=params.get("hotspots"),
        clash_cutoff_angstrom=float(params.get("clash_cutoff_angstrom", 2.0)),
        hotspot_contact_cutoff_angstrom=float(params.get("hotspot_contact_cutoff_angstrom", 4.0)),
        min_hotspot_hits=params.get("min_hotspot_hits"),
        crosswalk=params.get("crosswalk"),
        target_spec=params.get("target_spec"),
    )


REGISTERED_OPERATORS: dict[str, Callable[..., dict[str, Any]]] = {
    "receptor_aligned_ligand_rmsd": _op_receptor_aligned_ligand_rmsd,
    "chirality_audit": _op_chirality_audit,
    "specified_closure": _op_specified_closure,
    "clashes_and_hotspots": _op_clashes_and_hotspots,
}

__all__ = [
    "angle_degrees",
    "resolve_chain_roles",
    "target_chain_roles",
    "OPERATOR_VERSION",
    "REGISTERED_OPERATORS",
    "ALL_AA_3TO1",
    "BACKBONE_ATOMS",
    "CANONICAL_NUCLEOBASE_HEAVY",
    "D_AA_3TO1",
    "L_AA_3TO1",
    "NUCLEIC_BACKBONE_ATOMS",
    "NUCLEIC_LEAVING_ATOMS",
    "NUCLEIC_PHOSPHATE_ATOMS",
    "NUCLEIC_SUGAR_BACKBONE_ATOMS",
    "AtomRecord",
    "ChainRecord",
    "ParsedStructure",
    "ResidueRecord",
    "StructConnRecord",
    "ccd_component_parent",
    "ccd_polymer_heavy_atoms",
    "ProjectedSite",
    "CanonicalModelInput",
    "project_chain_for_canonical_model",
    "restore_designed_complex_pdb",
    "build_handoff_chain_list",
    "serialize_af3_request",
    "serialize_protenix_request",
    "parse_mmcif_text",
    "parse_pdb_text",
    "parse_structure_file",
    "parse_structure_text",
    "apply_rigid_transform",
    "direct_rmsd",
    "kabsch_align_proper",
    "mat3_det",
    "receptor_aligned_ligand_rmsd",
    "signed_tetrahedral_volume",
    "check_chirality",
    "check_specified_closure",
    "check_clashes_and_hotspots",
    "check_receptor_conservation",
    "infer_architecture_family",
    "compare_declared_sequence",
    "extract_lineage_chain",
    "append_lineage_chain",
    "generator_families_in_lineage",
    "check_orthogonality",
    "TargetResidue",
    "TargetChainMap",
    "ResidueMappingEntry",
    "ChainAlignmentResult",
    "aa_compatible",
    "comp_to_one_letter",
    "normalize_ins_code",
    "parse_residue_token",
    "build_target_chain_map",
    "map_target_to_observed_chain",
    "resolve_hotspots_on_chain",
    "resolve_hotspots_on_structure",
]
