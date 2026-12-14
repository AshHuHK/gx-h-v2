"""Unified single high-level entry point for ALL structural-biology plugins in GX.

Instead of each plugin (NACraft, RFDpoly, RFpeptides, Protenix, AF3, Boltz-2, AF2,
Stage-1 Filter, Eval Cards, future models) re-implementing TargetSpec loading, molecular-
instance extraction, reconciliation, covalent closure/chirality, interface physics, Kabsch
RMSD, multi-backend request projection, and dependency probing, every plugin calls ONE
shared upper-level facade:

  1. `prepare_target_inputs(...)`          — unified input object binding (structure + TargetSpec -> BoundSelection)
  2. `assess_complex(...)`                 — unified all-modality assessment (conservation + closure + chirality + interface + Kabsch RMSD + gx.entity_digest/2)
  3. `reconcile_and_handoff(...)`          — unified reconciliation, interface geometry & multi-backend handoff projection
  4. `build_cohort_v4(...)`                — strict frozen `gx.candidate_cohort/4` writer
  5. `dependencies_probe(...)`             — reusable `ctx.goal_methods` `dependencies` callback pinning `gx-bio-entity` content digest in `exec_key`
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .bundle import EntityBundle, parse_structure
from .geometry import (
    check_receptor_conservation,
    compute_interface_metrics,
    compute_receptor_aligned_rmsd,
)
from .handoff import (
    serialize_af3_request,
    serialize_handoff,
    serialize_protenix_request,
)
from .select import BoundEntity, BoundSelection, LocalCCDLookup, select_bound_entities
from .topology import (
    CovalentLinkSpec,
    DEFAULT_AMIDE_ANGLE_RANGE_DEG,
    DEFAULT_BOND_RANGES_ANGSTROM,
    DEFAULT_MIN_ABS_CHIRAL_VOLUME,
    canonical_cyclic_key,
    check_chirality,
    check_closure,
    compute_member_entity_digest,
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_json_atomic(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _load_target_spec_doc(path: str | Path | None) -> tuple[dict[str, Any] | None, list[str], list[Any], str | None]:
    if path is None:
        return None, [], [], None
    p = Path(path)
    if not p.is_file() or p.suffix.lower() != ".json":
        return None, [], [], None
    doc = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        return None, [], [], None
    chains: list[str] = []
    if isinstance(doc.get("entities"), list):
        for ent in doc["entities"]:
            if not isinstance(ent, Mapping):
                continue
            role = str(ent.get("role") or "receptor").strip().lower()
            if role in ("binder", "design", "designed", "aptamer", "candidate"):
                continue
            cid = str(ent.get("chain") or ent.get("auth_asym_id") or ent.get("chain_id") or "").strip()
            if cid and cid not in chains:
                chains.append(cid)
    if not chains:
        raw_tc = doc.get("target_chains") or doc.get("target_chain_id") or doc.get("target_chain")
        if isinstance(raw_tc, str):
            chains = [x.strip() for x in raw_tc.split(",") if x.strip()]
        elif isinstance(raw_tc, (list, tuple)):
            chains = [str(x).strip() for x in raw_tc if str(x).strip()]
    hs_raw = doc.get("hotspot_residues")
    if hs_raw is None:
        hs_raw = doc.get("hotspots")
    if not hs_raw:
        for ent in doc.get("entities") or []:
            if isinstance(ent, dict) and str(ent.get("role") or "").lower() in ("target", "receptor"):
                ent_hs = ent.get("hotspot_residues") or ent.get("hotspots")
                if ent_hs:
                    hs_raw = ent_hs
                    break
    hs: list[Any] = []
    if isinstance(hs_raw, list):
        for item in hs_raw:
            if isinstance(item, dict):
                hs.append(dict(item))
            elif str(item).strip():
                hs.append(str(item).strip())
    elif isinstance(hs_raw, str):
        hs = [x.strip() for x in hs_raw.split(",") if x.strip()]
    target_id = str(doc.get("target_id") or "").strip() or None
    return doc, chains, hs, target_id


def extract_chemistry_and_thresholds(
    target_spec: Mapping[str, Any] | None = None,
    evaluation_criteria: Mapping[str, Any] | None = None,
    *,
    chemistry_override: str | None = None,
) -> dict[str, Any]:
    """Read covalent chemistry and externalized numeric cutoffs from TargetSpec + evaluation_criteria."""
    dc = (target_spec.get("design_constraints") or {}) if isinstance(target_spec, Mapping) else {}
    crit = evaluation_criteria if isinstance(evaluation_criteria, Mapping) else {}
    gates = crit.get("gates") if isinstance(crit.get("gates"), Mapping) else {}
    topo_cfg = crit.get("topology") if isinstance(crit.get("topology"), Mapping) else {}
    geom_cfg = crit.get("geometry") if isinstance(crit.get("geometry"), Mapping) else {}

    chem = (
        chemistry_override
        or topo_cfg.get("chemistry")
        or crit.get("chemistry")
        or dc.get("chemistry")
    )
    if not chem and isinstance(target_spec, Mapping):
        for ent in target_spec.get("entities") or ():
            if isinstance(ent, Mapping) and str(ent.get("molecule") or "").strip().lower() == "cyclic_peptide":
                chem = "head_to_tail_amide"
                break
    chem_str = str(chem or "linear").strip().lower()

    raw_br = (
        topo_cfg.get("bond_range_angstrom")
        or gates.get("bond_range_angstrom")
        or crit.get("bond_range_angstrom")
        or dc.get("bond_range_angstrom")
    )
    if isinstance(raw_br, (list, tuple)) and len(raw_br) == 2:
        bond_range = (float(raw_br[0]), float(raw_br[1]))
    else:
        bond_range = DEFAULT_BOND_RANGES_ANGSTROM.get(chem_str, (1.20, 1.50))

    raw_ar = topo_cfg.get("amide_angle_range_deg") or crit.get("amide_angle_range_deg")
    angle_range = (
        (float(raw_ar[0]), float(raw_ar[1]))
        if isinstance(raw_ar, (list, tuple)) and len(raw_ar) == 2
        else DEFAULT_AMIDE_ANGLE_RANGE_DEG
    )

    min_vol = topo_cfg.get("min_abs_volume", crit.get("min_abs_volume", DEFAULT_MIN_ABS_CHIRAL_VOLUME))
    clash_cut = geom_cfg.get("clash_cutoff_angstrom", crit.get("clash_cutoff_angstrom", 2.0))
    contact_cut = geom_cfg.get("contact_cutoff_angstrom", crit.get("contact_cutoff_angstrom", 5.0))
    require_conn = bool(topo_cfg.get("require_struct_conn", crit.get("require_struct_conn", False)))
    exp_len = topo_cfg.get("expected_construct_length", crit.get("expected_construct_length", dc.get("expected_construct_length")))

    link_spec: CovalentLinkSpec | None = None
    if chem_str != "linear":
        ep1 = topo_cfg.get("endpoint1") or dc.get("endpoint1")
        ep2 = topo_cfg.get("endpoint2") or dc.get("endpoint2")
        link_spec = CovalentLinkSpec(
            chemistry=chem_str,
            endpoint1=(int(ep1[0]), str(ep1[1])) if isinstance(ep1, (list, tuple)) and len(ep1) == 2 else None,
            endpoint2=(int(ep2[0]), str(ep2[1])) if isinstance(ep2, (list, tuple)) and len(ep2) == 2 else None,
            endpoint_indexing=str(topo_cfg.get("endpoint_indexing") or dc.get("endpoint_indexing") or "1based"),
            expected_construct_length=int(exp_len) if exp_len is not None else None,
        )

    return {
        "chemistry": chem_str,
        "link_spec": link_spec,
        "bond_range_angstrom": bond_range,
        "amide_angle_range_deg": angle_range,
        "min_abs_volume": float(min_vol),
        "clash_cutoff_angstrom": float(clash_cut),
        "contact_cutoff_angstrom": float(contact_cut),
        "require_struct_conn": require_conn,
        "expected_construct_length": int(exp_len) if exp_len is not None else None,
    }


def dependencies_probe(
    extra_requirements: Mapping[str, str] | None = None,
    *,
    content_digest_packages: Sequence[str] = ("gx-bio-entity",),
    source_digest_key: str | None = None,
) -> Callable[..., dict[str, Any]]:
    """Return a reusable GX `ctx.goal_methods` `dependencies` callback pinning `gx-bio-entity` content SHA-256."""
    reqs: dict[str, str] = {"gx-bio-entity": ">=1.0.0", "gemmi": ">=0.6.7", "numpy": ">=1.24"}
    if extra_requirements:
        reqs.update({str(k): str(v) for k, v in extra_requirements.items()})
    cdigs = tuple(str(p) for p in content_digest_packages if str(p))

    def _dependencies(capability: str, executable: str, *, probe: Any) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"content_digest_packages": list(cdigs)}
        if source_digest_key:
            kwargs["source_digest_key"] = source_digest_key
        return probe(executable, reqs, **kwargs)

    return _dependencies


def prepare_target_inputs(
    *,
    structure_path: str | Path | None = None,
    target_spec_path: str | Path | None = None,
    target_spec: Mapping[str, Any] | None = None,
    target_chain: str = "",
    target_chains: Sequence[str] = (),
    ccd_pkl_path: str | Path | None = None,
) -> dict[str, Any]:
    """Unified input binding for any structural-biology generator or evaluator."""
    spec_doc: dict[str, Any] | None
    spec_chains: list[str]
    hotspots: list[Any]
    target_id: str | None
    if target_spec is not None:
        spec_doc = dict(target_spec)
        spec_chains, hotspots, target_id = [], [], (str(spec_doc.get("target_id") or "").strip() or None)
    else:
        spec_doc, spec_chains, hotspots, target_id = _load_target_spec_doc(target_spec_path)

    result: dict[str, Any] = {
        "target_spec": spec_doc,
        "target_chains": list(spec_chains),
        "hotspots": hotspots,
        "target_id": target_id,
        "selection": None,
        "target_entities": [],
        "source_chain_map": {},
        "resolved_instances": [],
        "topology_config": extract_chemistry_and_thresholds(spec_doc),
    }
    if structure_path is None or not Path(structure_path).is_file():
        return result

    bundle = parse_structure(structure_path)
    explicit_chains: list[str] = []
    if target_chain.strip():
        explicit_chains = [x.strip() for x in target_chain.split(",") if x.strip()]
    elif target_chains and not spec_doc:
        explicit_chains = [str(c).strip() for c in target_chains if str(c).strip()]
    elif spec_chains and not spec_doc:
        explicit_chains = list(spec_chains)

    ccd_lookup = LocalCCDLookup(ccd_pkl_path) if ccd_pkl_path else LocalCCDLookup(None)
    sel = select_bound_entities(
        bundle,
        target_chains=explicit_chains,
        target_spec=spec_doc if not explicit_chains else None,
        ccd_lookup=ccd_lookup,
    )
    if sel.unresolved_reasons:
        raise ValueError(f"Unresolved target entities in {structure_path}: {', '.join(sel.unresolved_reasons)}")

    entities: list[tuple[str, str]] = []
    source_chain_for_idx: dict[str, str] = {}
    resolved_rows: list[dict[str, Any]] = []
    for ent in sel.receptors():
        if ent.entity_kind == "ligand":
            if ent.smiles:
                mol_type, val = "ligand", ent.smiles
            elif ent.ccd_codes:
                mol_type, val = "ccd", ent.ccd_codes[0]
            else:
                raise ValueError(f"Ligand target {ent.output_chain_id} lacks both CCD and SMILES")
        else:
            mol_type = str(ent.polymer_type or "protein")
            val = ent.sequence
        entities.append((mol_type, val))
        if ent.source_auth_asym_id:
            source_chain_for_idx[str(len(entities) - 1)] = ent.source_auth_asym_id
        resolved_rows.append({
            "mol_type": mol_type,
            "value": val,
            "source_chain_id": ent.source_auth_asym_id,
            "coord_chain_id": ent.instance.auth_asym_id if ent.instance else ent.source_auth_asym_id,
            "label_asym_id": ent.source_label_asym_id,
            "instance_key": ent.instance.instance_key if ent.instance else None,
        })
    result.update(
        selection=sel,
        target_entities=entities,
        source_chain_map=source_chain_for_idx,
        resolved_instances=resolved_rows,
    )
    return result


def assess_complex(
    structure_path: str | Path,
    *,
    target_spec: Mapping[str, Any] | None = None,
    evaluation_criteria: Mapping[str, Any] | None = None,
    reference_structure_path: str | Path | None = None,
    binder_chains: Sequence[str] = (),
    receptor_chains: Sequence[str] = (),
    reference_binder_chains: Sequence[str] | None = None,
    reference_receptor_chains: Sequence[str] | None = None,
    required_entities: Sequence[Mapping[str, Any]] | None = None,
    chemistry: str | None = None,
    link_spec: CovalentLinkSpec | None = None,
    ccd_lookup: LocalCCDLookup | None = None,
    model_name: str | None = None,
) -> dict[str, Any]:
    """Single all-modality structural assessment facade (protein, RNA/DNA, small molecule, macrocycle, D-AA).

    Computes EntityBundle, BoundSelection, receptor conservation, covalent closure, L/D-AA
    stereochemistry (with reference D->L proxy check), water-clean interface metrics, receptor-aligned
    Kabsch RMSD (when reference supplied), and `gx.entity_digest/2` (strictly distinct from `structure_sha256`).
    """
    cfg = extract_chemistry_and_thresholds(target_spec, evaluation_criteria, chemistry_override=chemistry)
    eff_link = link_spec if link_spec is not None else cfg["link_spec"]
    eff_chem = eff_link.chemistry if eff_link is not None else cfg["chemistry"]

    bundle = parse_structure(structure_path, model_name=model_name)
    selection = select_bound_entities(
        bundle,
        required_entities=required_entities,
        target_spec=target_spec if not (binder_chains or receptor_chains or required_entities) else None,
        binder_chains=binder_chains,
        target_chains=receptor_chains,
        ccd_lookup=ccd_lookup or LocalCCDLookup(None),
    )

    ref_selection: BoundSelection | None = None
    ref_binder_inst = None
    if reference_structure_path is not None and Path(reference_structure_path).is_file():
        ref_bundle = parse_structure(reference_structure_path)
        ref_b_chains = list(reference_binder_chains) if reference_binder_chains is not None else list(binder_chains)
        ref_r_chains = list(reference_receptor_chains) if reference_receptor_chains is not None else list(receptor_chains)
        # If output renamed a monomer chain (e.g. input 'L' -> AF3/Protenix 'A'), fall back to sole polymer.
        if ref_b_chains and not any(i.auth_asym_id in ref_b_chains for i in ref_bundle.polymers()):
            ref_polys = ref_bundle.polymers()
            if len(ref_polys) == 1 and not ref_r_chains:
                ref_b_chains = [ref_polys[0].auth_asym_id]
        ref_selection = select_bound_entities(
            ref_bundle,
            target_spec=target_spec if not (ref_b_chains or ref_r_chains) else None,
            binder_chains=ref_b_chains,
            target_chains=ref_r_chains,
            ccd_lookup=ccd_lookup or LocalCCDLookup(None),
        )
        ref_binders = ref_selection.binders()
        if ref_binders and ref_binders[0].instance is not None:
            ref_binder_inst = ref_binders[0].instance

    binders = selection.binders()
    binder_inst = binders[0].instance if binders else None

    rec_cons = check_receptor_conservation(selection)
    iface = compute_interface_metrics(
        selection,
        clash_cutoff_angstrom=cfg["clash_cutoff_angstrom"],
        contact_cutoff_angstrom=cfg["contact_cutoff_angstrom"],
    )
    rmsd = compute_receptor_aligned_rmsd(selection, ref_selection) if ref_selection is not None else None

    if binder_inst is not None and binder_inst.entity_kind == "polymer":
        closure = check_closure(
            bundle,
            binder_inst,
            chemistry=eff_chem,
            link_spec=eff_link,
            bond_range_angstrom=cfg["bond_range_angstrom"],
            amide_angle_range_deg=cfg["amide_angle_range_deg"],
            require_struct_conn=cfg["require_struct_conn"],
            expected_construct_length=cfg["expected_construct_length"],
        )
        chirality = check_chirality(
            bundle,
            binder_inst,
            reference_instance=ref_binder_inst,
            min_abs_volume=cfg["min_abs_volume"],
        )
        canon_key = canonical_cyclic_key(binder_inst.sequence, eff_chem, comp_ids=binder_inst.comp_ids)
    else:
        closure = {"chemistry": eff_chem, "cyclic_required": eff_chem != "linear", "verdict": "NOT_APPLICABLE"}
        chirality = {"verdict": "NOT_APPLICABLE", "inverted_centers": 0, "proxy_residue_substitution_count": 0}
        canon_key = None

    entity_sha, entity_ver = compute_member_entity_digest(
        binder_inst,
        chemistry=eff_chem,
        covalent_links=([closure["endpoints"]] if isinstance(closure.get("endpoints"), Mapping) else ()),
    )

    return {
        "bundle": bundle,
        "selection": selection,
        "structure_sha256": bundle.sha256,
        "member_entity_sha256": entity_sha,
        "member_entity_digest_version": entity_ver,
        "canonical_key": canon_key,
        "chemistry": eff_chem,
        "thresholds_applied": {
            "bond_range_angstrom": list(cfg["bond_range_angstrom"]),
            "amide_angle_range_deg": list(cfg["amide_angle_range_deg"]),
            "min_abs_volume": cfg["min_abs_volume"],
            "clash_cutoff_angstrom": cfg["clash_cutoff_angstrom"],
            "contact_cutoff_angstrom": cfg["contact_cutoff_angstrom"],
            "require_struct_conn": cfg["require_struct_conn"],
            "expected_construct_length": cfg["expected_construct_length"],
        },
        "closure": closure,
        "chirality": chirality,
        "receptor_conservation": rec_cons,
        "interface": iface,
        "rmsd": rmsd,
        "non_finite_atoms": bundle.non_finite_atom_count,
    }


def reconcile_and_handoff(
    structure_path: str | Path,
    *,
    name: str,
    required_entities: Sequence[Mapping[str, Any]] | None = None,
    target_spec: Mapping[str, Any] | None = None,
    binder_chains: Sequence[str] = (),
    receptor_chains: Sequence[str] = (),
    sequence_overrides: Mapping[str, str] | None = None,
    msa_index: Mapping[str, Any] | None = None,
    seed: int = 1,
    seeds: Sequence[int] | None = None,
    ccd_pkl_path: str | Path | None = None,
    ccd_lookup: LocalCCDLookup | None = None,
    ccd_mirror: str | Path | None = None,
    covalent_links: Mapping[str, CovalentLinkSpec] | CovalentLinkSpec | None = None,
    out_dir: str | Path | None = None,
    handoff_dir: str | Path | None = None,
    state_index: int = 0,
    clash_cutoff: float = 2.0,
) -> dict[str, Any]:
    """Unified single-pass reconciliation, interface geometry, and AF3/Protenix handoff projection."""
    if ccd_lookup is None:
        if ccd_pkl_path is not None and Path(ccd_pkl_path).is_file():
            ccd_lookup = LocalCCDLookup(ccd_pkl_path)
        else:
            cache_dir = os.environ.get("NACRAFT_BOLTZ_CACHE")
            ccd_lookup = LocalCCDLookup(Path(cache_dir) / "ccd.pkl") if (cache_dir and (Path(cache_dir) / "ccd.pkl").is_file()) else LocalCCDLookup(None)

    bundle = parse_structure(structure_path)
    selection = select_bound_entities(
        bundle,
        required_entities=required_entities,
        target_spec=target_spec,
        binder_chains=binder_chains,
        target_chains=receptor_chains,
        ccd_lookup=ccd_lookup,
    )
    if sequence_overrides:
        new_ents = []
        for e in selection.entities:
            if e.entity_kind == "polymer" and e.output_chain_id in sequence_overrides and sequence_overrides[e.output_chain_id]:
                seq = str(sequence_overrides[e.output_chain_id]).strip().upper()
                new_ents.append(BoundEntity(
                    output_chain_id=e.output_chain_id,
                    role=e.role,
                    entity_kind=e.entity_kind,
                    polymer_type=e.polymer_type,
                    sequence=seq,
                    ccd_codes=e.ccd_codes,
                    smiles=e.smiles,
                    source_auth_asym_id=e.source_auth_asym_id,
                    source_label_asym_id=e.source_label_asym_id,
                    instance=e.instance,
                    identity_status=e.identity_status,
                    identity_detail=e.identity_detail,
                    conserved=e.conserved,
                    mutation_count=e.mutation_count,
                    auto_generated_complement=e.auto_generated_complement,
                ))
            else:
                new_ents.append(e)
        selection = BoundSelection(
            bundle=selection.bundle,
            entities=tuple(new_ents),
            target_chain_map=selection.target_chain_map,
            target_subchain_map=selection.target_subchain_map,
            unresolved_reasons=selection.unresolved_reasons,
        )

    chain_manifest = selection.manifest_list()
    rec_cons = check_receptor_conservation(selection)
    entity_mismatches = [
        f"{e['chain_id']}:{e.get('mismatch_detail') or 'coordinate_mismatch'}"
        for e in chain_manifest if e.get("coordinate_mismatch")
    ]
    entity_unverified = [
        f"{e['chain_id']}:{e.get('unverified_detail') or 'identity_unverified'}"
        for e in chain_manifest if e.get("identity_unverified")
    ]
    if bundle.non_finite_atom_count > 0:
        entity_mismatches.append(f"non_finite_atoms:{bundle.non_finite_atom_count}")

    af3_req, af3_skip, af3_msa_acc = serialize_af3_request(
        selection,
        name=name,
        seed=seed,
        seeds=seeds,
        msa_index=msa_index,
        covalent_links=covalent_links,
        ccd_mirror=ccd_mirror,
    )
    ptx_req, ptx_skip = serialize_protenix_request(
        selection,
        name=name,
        covalent_links=covalent_links,
    )

    af3_rel = af3_sha = ptx_rel = ptx_sha = None
    if handoff_dir is not None:
        hdir = Path(handoff_dir)
        odir = Path(out_dir) if out_dir is not None else hdir.parent
        if af3_req is not None:
            p = hdir / f"{name}_af3.json"
            _write_json_atomic(p, af3_req)
            af3_rel, af3_sha = str(p.relative_to(odir)), _sha256_file(p)
        if ptx_req is not None:
            p = hdir / f"{name}_protenix.json"
            _write_json_atomic(p, ptx_req)
            ptx_rel, ptx_sha = str(p.relative_to(odir)), _sha256_file(p)

    iface = compute_interface_metrics(selection, clash_cutoff_angstrom=clash_cutoff)
    if iface["binder_heavy_atoms"] == 0 and iface["receptor_heavy_atoms"] == 0:
        iface = None
    else:
        iface["binder_chain"] = iface["binder_chains"][0] if iface["binder_chains"] else "A"
        iface["polymer_receptor_chains"] = [
            e.output_chain_id for e in selection.receptors() if e.entity_kind == "polymer" and e.instance is not None
        ]
        iface["non_polymer_receptor_chains"] = [
            e.output_chain_id for e in selection.receptors() if e.entity_kind != "polymer" and e.instance is not None
        ]

    rec_ids = [e.output_chain_id for e in selection.receptors()]
    binders = selection.binders()
    b_inst = binders[0].instance if binders else None
    cm_state: dict[str, Any] = {
        "receptor_chains": rec_ids,
        "binder_chain": binders[0].output_chain_id if binders else "A",
    }
    if state_index == 0:
        if selection.target_chain_map:
            cm_state["target_chain_map"] = dict(selection.target_chain_map)
        if selection.target_subchain_map:
            cm_state["target_subchain_map"] = dict(selection.target_subchain_map)

    return {
        "parsed": bundle,
        "selection": selection,
        "chains": chain_manifest,
        "chain_manifest": chain_manifest,
        "receptor_conservation": rec_cons["receptors"],
        "receptor_conservation_summary": rec_cons,
        "entity_mismatches": entity_mismatches,
        "entity_unverified": entity_unverified,
        "non_finite_atoms": bundle.non_finite_atom_count,
        "chain_mapping": cm_state,
        "interface": iface,
        "valid_backbone_fraction": b_inst.valid_backbone_fraction if b_inst is not None else None,
        "valid_sidechain_atom_fraction": b_inst.valid_sidechain_atom_fraction if b_inst is not None else None,
        "af3_request": af3_req,
        "af3_skip_reason": af3_skip,
        "af3_msa_accounting": af3_msa_acc,
        "protenix_request": ptx_req,
        "protenix_skip_reason": ptx_skip,
        "handoff_requests": {
            "af3_path": af3_rel,
            "af3_sha256": af3_sha,
            "af3_skip_reason": af3_skip,
            "af3_msa_accounting": af3_msa_acc,
            "protenix_path": ptx_rel,
            "protenix_sha256": ptx_sha,
            "protenix_skip_reason": ptx_skip,
        },
    }
